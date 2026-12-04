"""Contract tests for external KnowledgeReference, KnowledgeExport, repair citations, and Benchmark knowledge_mode."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from fastapi import HTTPException
from pydantic import ValidationError

from app.design_provider import ModelProposal
from app.design_repair import repair_once
from app.generation_benchmark import BenchmarkNextInput, EvaluationInput, run_case, summary
from app.generation_cases import CASES, expected_plan
from app.knowledge_contract import (
    CONTRACT_VERSION,
    MAX_CONTENT_CHARS,
    MAX_KNOWLEDGE_REFS,
    KnowledgeRejection,
    contains_secret_pattern,
    content_digest,
    sanitize_knowledge_citations,
    validate_knowledge_refs,
)
from app.knowledge_export import (
    CATALOG_UPDATED_AT,
    _parse_kinds,
    _project_profile_item,
    _project_version_item,
    build_knowledge_export,
    gate_rule_catalog_items,
)


def _valid_project_ref(**overrides):
    content = overrides.pop('content', '有效订单指 status IN (2, 3) 且排除测试账号。')
    base = {
        'ref_id': 'doc:glossary:valid-order#1',
        'source_kind': 'glossary',
        'scope': 'project_scoped',
        'tenant_id': 't1',
        'project_id': 'p1',
        'title': '有效订单业务口径',
        'content': content,
        'content_sha256': content_digest(content),
    }
    base.update(overrides)
    return base


class KnowledgeContractTests(unittest.TestCase):
    def test_valid_project_and_global_refs_produce_prompt_and_fingerprint_projections(self):
        global_content = '可空源字段映射至非空目标字段时须声明 quality.not_null。'
        refs = [
            _valid_project_ref(),
            {
                'ref_id': 'rule:nullability#1',
                'source_kind': 'engine_rule',
                'scope': 'global_readonly',
                'title': '非空规则',
                'content': global_content,
            },
        ]
        validated = validate_knowledge_refs(refs, tenant_id='t1', project_id='p1')
        self.assertEqual(len(validated.prompt_items), 2)
        self.assertEqual(len(validated.fingerprints), 2)
        self.assertEqual(validated.prompt_items[0]['content'], '有效订单指 status IN (2, 3) 且排除测试账号。')
        # Fingerprints must never retain raw content bodies.
        for fp in validated.fingerprints:
            self.assertNotIn('content', fp)
            self.assertEqual(len(fp['content_sha256']), 64)
        self.assertEqual(validated.fingerprints[1]['content_sha256'], content_digest(global_content))

    def test_fail_closed_rejects_limit_size_extra_fields_and_duplicates(self):
        too_many = [_valid_project_ref(ref_id=f'ref:{i}') for i in range(MAX_KNOWLEDGE_REFS + 1)]
        with self.assertRaises(KnowledgeRejection) as ctx:
            validate_knowledge_refs(too_many, tenant_id='t1', project_id='p1')
        self.assertEqual(ctx.exception.reason, 'limit_exceeded')

        oversized = [_valid_project_ref(content='x' * (MAX_CONTENT_CHARS + 1), content_sha256=None)]
        with self.assertRaises(KnowledgeRejection) as ctx:
            validate_knowledge_refs(oversized, tenant_id='t1', project_id='p1')
        self.assertEqual(ctx.exception.reason, 'invalid_schema')

        extra_field = [_valid_project_ref(unexpected='nope')]
        with self.assertRaises(KnowledgeRejection) as ctx:
            validate_knowledge_refs(extra_field, tenant_id='t1', project_id='p1')
        self.assertEqual(ctx.exception.reason, 'invalid_schema')

        duplicate = [_valid_project_ref(ref_id='dup-1'), _valid_project_ref(ref_id='dup-1')]
        with self.assertRaises(KnowledgeRejection) as ctx:
            validate_knowledge_refs(duplicate, tenant_id='t1', project_id='p1')
        self.assertEqual(ctx.exception.reason, 'duplicate_ref_id')

    def test_fail_closed_enforces_tenant_project_and_global_scope_isolation(self):
        cross_project = [_valid_project_ref(project_id='p2')]
        with self.assertRaises(KnowledgeRejection) as ctx:
            validate_knowledge_refs(cross_project, tenant_id='t1', project_id='p1')
        self.assertEqual(ctx.exception.reason, 'scope_mismatch')

        cross_tenant = [_valid_project_ref(tenant_id='t2')]
        with self.assertRaises(KnowledgeRejection) as ctx:
            validate_knowledge_refs(cross_tenant, tenant_id='t1', project_id='p1')
        self.assertEqual(ctx.exception.reason, 'scope_mismatch')

        global_with_tenant = [{
            'ref_id': 'rule:bad-global',
            'source_kind': 'engine_rule',
            'scope': 'global_readonly',
            'tenant_id': 't1',
            'title': '非法绑定租户的全局规则',
            'content': 'test content',
        }]
        with self.assertRaises(KnowledgeRejection) as ctx:
            validate_knowledge_refs(global_with_tenant, tenant_id='t1', project_id='p1')
        self.assertEqual(ctx.exception.reason, 'scope_mismatch')

        metadata_as_global = [{
            'ref_id': 'profile:bad-global',
            'source_kind': 'metadata_summary',
            'scope': 'global_readonly',
            'title': '非法全局元数据',
            'content': 'table orders',
        }]
        with self.assertRaises(KnowledgeRejection) as ctx:
            validate_knowledge_refs(metadata_as_global, tenant_id='t1', project_id='p1')
        self.assertEqual(ctx.exception.reason, 'scope_mismatch')

    def test_fail_closed_rejects_digest_mismatch_and_secret_patterns(self):
        bad_digest = [_valid_project_ref(content_sha256='0' * 64)]
        with self.assertRaises(KnowledgeRejection) as ctx:
            validate_knowledge_refs(bad_digest, tenant_id='t1', project_id='p1')
        self.assertEqual(ctx.exception.reason, 'digest_mismatch')

        secret_samples = [
            'connect with password=SuperSecretPassword123',
            'Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc.def',
            'mysql://root:mysecretpass@10.0.0.5:3306/orders',
            'api_key: sk-1234567890abcdefghijklmnop',
            '-----BEGIN PRIVATE KEY-----\nMIIE...',
        ]
        for sample in secret_samples:
            self.assertTrue(contains_secret_pattern(sample), sample)
            with self.assertRaises(KnowledgeRejection) as ctx:
                validate_knowledge_refs([_valid_project_ref(content=sample, content_sha256=None)], tenant_id='t1', project_id='p1')
            self.assertEqual(ctx.exception.reason, 'secret_pattern_detected')

        # Benign domain documentation should not false-positive.
        benign = '连接对象只保存 secret_reference_id，不包含凭据原文；遵循 password 策略文档。'
        self.assertFalse(contains_secret_pattern(benign))
        validated = validate_knowledge_refs([_valid_project_ref(content=benign, content_sha256=None)], tenant_id='t1', project_id='p1')
        self.assertEqual(len(validated.fingerprints), 1)

    def test_sanitize_citations_drops_unexpected_fields(self):
        cleaned = sanitize_knowledge_citations([
            {'ref_id': 'r1', 'source_kind': 'glossary', 'scope': 'project_scoped',
             'content_sha256': 'a' * 64, 'content': 'SHOULD_BE_DROPPED', 'phase': 'design', 'round': 1},
        ])
        self.assertEqual(len(cleaned), 1)
        self.assertNotIn('content', cleaned[0])
        self.assertEqual(cleaned[0]['phase'], 'design')
        self.assertEqual(cleaned[0]['round'], 1)


class KnowledgeExportTests(unittest.TestCase):
    def test_profile_export_strips_samples_and_secret_references_and_roundtrips(self):
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        connection = SimpleNamespace(
            id='conn-1', name='orders_mysql', kind='mysql', direction='source',
            resource_id='mysql_orders', secret_reference_id='sec-999', secret_version=3,
        )
        profile = SimpleNamespace(
            id='prof-1', tenant_id='t1', project_id='p1', connection_id='conn-1',
            secret_reference_id='sec-999', secret_version=3, schema_hash='h' * 64,
            created_at=now,
            content={
                'tables': [{
                    'name': 'orders',
                    'columns': [{'name': 'id', 'type': 'bigint', 'nullable': False, 'key': 'PRI'}],
                    'approx_rows': 1000,
                    'approx_bytes': 65536,
                    'statistics_kind': 'server_estimate',
                    'samples': [{'id': 'RAW_OR_MASKED_SAMPLE_SENTINEL'}],
                }],
            },
        )
        item = _project_profile_item(connection, profile)
        self.assertNotIn('RAW_OR_MASKED_SAMPLE_SENTINEL', item['content'])
        self.assertNotIn('sec-999', item['content'])
        self.assertNotIn('samples', item['payload']['tables'][0])
        # Exported item round-trips cleanly into KnowledgeReference validation.
        ref = {k: item[k] for k in ('ref_id', 'source_kind', 'scope', 'tenant_id', 'project_id', 'title', 'content', 'content_sha256')}
        validated = validate_knowledge_refs([ref], tenant_id='t1', project_id='p1')
        self.assertEqual(validated.fingerprints[0]['ref_id'], 'profile:prof-1')

    def test_frozen_version_export_contains_logical_plan_without_credentials(self):
        now = datetime(2026, 12, 2, 12, 5, tzinfo=timezone.utc)
        row = SimpleNamespace(
            id='ver-1', tenant_id='t1', project_id='p1', candidate_id='cand-1',
            candidate_revision=2, name='orders_to_doris',
            execution_sha256='e' * 64, bundle_sha256='b' * 64, created_at=now,
            frozen={
                'versions': {'compiler': 'studio-plan-v1'},
                'normalized_plan': {'version': 'etl-plan-v1', 'mode': 'bounded_full', 'mappings': [{'source': 'id', 'target': 'id', 'operation': 'direct'}]},
                'hocon': 'credential: "secret://sec-999/versions/1"',
            },
        )
        item = _project_version_item(row)
        self.assertNotIn('secret://', item['content'])
        self.assertNotIn('sec-999', item['content'])
        ref = {k: item[k] for k in ('ref_id', 'source_kind', 'scope', 'tenant_id', 'project_id', 'title', 'content', 'content_sha256')}
        validated = validate_knowledge_refs([ref], tenant_id='t1', project_id='p1')
        self.assertEqual(validated.fingerprints[0]['ref_id'], 'version:ver-1')

    def test_gate_rule_catalog_items_are_valid_global_readonly_refs(self):
        items = gate_rule_catalog_items()
        self.assertGreaterEqual(len(items), 4)
        refs = [{k: item[k] for k in ('ref_id', 'source_kind', 'scope', 'tenant_id', 'project_id', 'title', 'content', 'content_sha256')}
                for item in items]
        validated = validate_knowledge_refs(refs, tenant_id='any-t', project_id='any-p')
        self.assertEqual(len(validated.fingerprints), len(items))
        self.assertIsNotNone(CATALOG_UPDATED_AT.tzinfo)
        self.assertEqual(_parse_kinds(['metadata_profiles,gate_rules']), ['metadata_profiles', 'gate_rules'])
        with self.assertRaises(HTTPException):
            _parse_kinds(['unfrozen_candidates'])

    def test_build_knowledge_export_filters_latest_profile_project_scope_and_cursor(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session as OrmSession
        from app.db import Base
        from app.models import Account, Connection, MetadataProfile, Project, Tenant
        from app.studio import Candidate
        from app.versions import PipelineVersion

        eng = create_engine('sqlite:///:memory:')
        Base.metadata.create_all(eng, tables=[
            Tenant.__table__, Project.__table__, Account.__table__,
            Connection.__table__, MetadataProfile.__table__,
            Candidate.__table__, PipelineVersion.__table__,
        ])
        t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(hours=1)
        t2 = t0 + timedelta(hours=2)
        with OrmSession(eng) as db:
            db.add(Tenant(id='t1', slug='demo', name='Demo'))
            db.add(Project(id='p1', tenant_id='t1', slug='p1', name='P1'))
            db.add(Project(id='p2', tenant_id='t1', slug='p2', name='P2'))
            db.add(Account(id='u1', tenant_id='t1', username='maker', display_name='Maker', password_hash='x'))
            db.add(Connection(id='c1', tenant_id='t1', project_id='p1', name='orders_mysql',
                              resource_id='mysql_orders', resource_fingerprint='f' * 64,
                              kind='mysql', direction='source', secret_reference_id='s1', secret_version=1))
            db.add(Connection(id='c2', tenant_id='t1', project_id='p2', name='other_proj',
                              resource_id='mysql_other', resource_fingerprint='f' * 64,
                              kind='mysql', direction='source', secret_reference_id='s2', secret_version=1))
            # Older and newer profile for c1; only latest should be exported.
            db.add(MetadataProfile(id='prof-old', tenant_id='t1', project_id='p1', connection_id='c1',
                                   secret_reference_id='s1', secret_version=1, resource_id='mysql_orders',
                                   resource_fingerprint='f' * 64, schema_hash='1' * 64,
                                   content={'tables': [{'name': 'orders', 'columns': [{'name': 'id', 'type': 'bigint', 'nullable': False, 'key': 'PRI'}], 'samples': [{'id': 'SECRET_OLD'}]}]},
                                   created_at=t0))
            db.add(MetadataProfile(id='prof-new', tenant_id='t1', project_id='p1', connection_id='c1',
                                   secret_reference_id='s1', secret_version=1, resource_id='mysql_orders',
                                   resource_fingerprint='f' * 64, schema_hash='2' * 64,
                                   content={'tables': [{'name': 'orders', 'columns': [{'name': 'id', 'type': 'bigint', 'nullable': False, 'key': 'PRI'}], 'samples': [{'id': 'SECRET_NEW'}]}]},
                                   created_at=t1))
            db.add(MetadataProfile(id='prof-p2', tenant_id='t1', project_id='p2', connection_id='c2',
                                   secret_reference_id='s2', secret_version=1, resource_id='mysql_other',
                                   resource_fingerprint='f' * 64, schema_hash='3' * 64,
                                   content={'tables': [{'name': 'secret_table', 'columns': []}]},
                                   created_at=t1))
            # Unfrozen candidate (must NOT appear) + frozen version (MUST appear).
            db.add(Candidate(id='cand-1', tenant_id='t1', project_id='p1', owner_id='u1',
                             name='draft_orders', revision=1, plan={'version': 'etl-plan-v1'}, assessment={'passed': False}))
            db.add(PipelineVersion(id='ver-1', tenant_id='t1', project_id='p1', owner_id='u1',
                                   candidate_id='cand-1', candidate_revision=1, name='orders_v1',
                                   execution_sha256='e' * 64, bundle_sha256='b' * 64,
                                   frozen={'versions': {'compiler': 'studio-plan-v1'}, 'normalized_plan': {'version': 'etl-plan-v1'}},
                                   artifacts={}, artifact_hashes={}, created_at=t2))
            db.commit()

            full = build_knowledge_export(db, 't1', 'p1', kinds=['metadata_profiles', 'frozen_versions', 'gate_rules'])
            ref_ids = [item['ref_id'] for item in full['items']]
            self.assertIn('profile:prof-new', ref_ids)
            self.assertNotIn('profile:prof-old', ref_ids)
            self.assertNotIn('profile:prof-p2', ref_ids)
            self.assertIn('version:ver-1', ref_ids)
            self.assertEqual(full['counts']['metadata_profiles'], 1)
            self.assertEqual(full['counts']['frozen_versions'], 1)
            self.assertGreaterEqual(full['counts']['gate_rules'], 4)
            self.assertNotIn('SECRET_NEW', str(full))
            self.assertNotIn('draft_orders', str(full))

            # Incremental cursor after t1 should return ONLY version:ver-1 (t2) and gate_rules (CATALOG_UPDATED_AT > t1).
            inc = build_knowledge_export(db, 't1', 'p1', kinds=['metadata_profiles', 'frozen_versions'], updated_after=t1)
            self.assertEqual([item['ref_id'] for item in inc['items']], ['version:ver-1'])
            self.assertEqual(inc['counts'], {'metadata_profiles': 0, 'frozen_versions': 1})
            self.assertEqual(inc['next_cursor'], t2.isoformat())


class RepairAndBenchmarkKnowledgeTests(unittest.TestCase):
    def test_repair_once_passes_knowledge_and_records_fingerprints_only_without_bypassing_protected_fields(self):
        raw_plan = {
            'version': 'etl-plan-v1', 'mode': 'bounded_full',
            'source': {'connection_id': 's', 'profile_id': 'sp', 'table': 'customers'},
            'target': {'connection_id': 't', 'profile_id': 'tp', 'table': 'customers'},
            'mappings': [{'source': 'id', 'target': 'id', 'operation': 'typo'}],
            'quality': [{'kind': 'not_null', 'field': 'id'}], 'budget': {'max_rows': 10},
            'tools': ['mysql.read', 'doris.write'],
        }
        state = {
            'plan': raw_plan,
            'assessment': {'passed': False, 'gates': [{'gate': 'syntax', 'passed': False, 'errors': []}]},
            'status': 'blocked', 'requirement': '客户同步', 'answers': [], 'repair_count': 0, 'repair_history': [],
        }
        validated = validate_knowledge_refs([_valid_project_ref()], tenant_id='t1', project_id='p1')
        seen_contexts = []

        def propose(context):
            seen_contexts.append(context)
            # Attempt a protected budget change despite knowledge reference.
            mutated = {**raw_plan, 'mappings': [{'source': 'id', 'target': 'id', 'operation': 'direct'}], 'budget': {'max_rows': 99999}}
            return ModelProposal(plan=mutated)

        assess = lambda p: {'passed': True, 'gates': [{'gate': 'syntax', 'passed': True}]}
        result = repair_once(
            state, SimpleNamespace(propose=propose), assess, [],
            knowledge_refs=validated.prompt_items, knowledge_fingerprints=validated.fingerprints,
        )
        self.assertEqual(result['status'], 'human_required')
        self.assertEqual(result['failure']['code'], 'protected_change')
        self.assertIn('knowledge_references', seen_contexts[0])
        self.assertEqual(len(result['knowledge_citations']), 1)
        self.assertNotIn('content', result['knowledge_citations'][0])
        self.assertEqual(result['knowledge_citations'][0]['phase'], 'repair')
        self.assertEqual(result['knowledge_citations'][0]['round'], 1)

    def test_benchmark_supports_knowledge_mode_and_aggregates_knowledge_summary(self):
        binding = {
            'source': {'connection_id': 's', 'profile_id': 'sp', 'table': 'customers'},
            'target': {'connection_id': 't', 'profile_id': 'tp', 'table': 'benchmark_customers'},
            'mappings': [{'source': name, 'target': name} for name in ('id', 'email', 'full_name')],
            'text_field': 'full_name', 'base_quality': [],
        }
        case = dict(CASES[0], requirement='sync customers', expected=expected_plan(CASES[0], binding), metadata=[])
        validated = validate_knowledge_refs([_valid_project_ref()], tenant_id='t1', project_id='p1')
        seen = []

        class EchoProvider:
            def propose(self, context):
                seen.append(context)
                return ModelProposal(plan=case['expected'])

        assessor = lambda raw: {'passed': True, 'gates': [{'gate': 'syntax', 'passed': True, 'errors': []}]}
        completed = run_case(
            case, EchoProvider(), assessor,
            knowledge_refs=validated.prompt_items, knowledge_fingerprints=validated.fingerprints,
        )
        self.assertTrue(completed['final_correct'])
        self.assertIn('knowledge_references', seen[0])
        self.assertEqual(len(completed['knowledge_citations']), 1)
        self.assertNotIn('content', completed['knowledge_citations'][0])

        report_summary = summary([completed], real_model=False, knowledge_mode='external_rag')
        self.assertEqual(report_summary['knowledge_mode'], 'external_rag')
        self.assertEqual(report_summary['knowledge_summary']['cases_with_knowledge'], 1)
        self.assertEqual(report_summary['knowledge_summary']['total_citations'], 1)
        self.assertEqual(report_summary['knowledge_summary']['source_kind_counts'], {'glossary': 1})
        # Demo/test provider scores never satisfy real_model target_met.
        self.assertFalse(report_summary['target_met'])

        # Schema validation checks for EvaluationInput & BenchmarkNextInput.
        eval_default = EvaluationInput(model_profile_id='demo', bindings={})
        self.assertEqual(eval_default.knowledge_mode, 'none')
        eval_rag = EvaluationInput(model_profile_id='demo', bindings={}, knowledge_mode='external_rag')
        self.assertEqual(eval_rag.knowledge_mode, 'external_rag')
        with self.assertRaises(ValidationError):
            EvaluationInput(model_profile_id='demo', bindings={}, knowledge_mode='invalid_mode')
        next_body = BenchmarkNextInput(knowledge_refs=[_valid_project_ref()])
        self.assertEqual(len(next_body.knowledge_refs), 1)
        self.assertEqual(CONTRACT_VERSION, 'knowledge-contract-v1')


if __name__ == '__main__':
    unittest.main()
