"""Sanitized read-only KnowledgeExport boundary for external RAG index ingestion.

Exports only stable, tenant/project-scoped sanitized facts:
- Latest sanitized MetadataProfile per connection (no samples, no secret references)
- Frozen PipelineVersions logical plan and mappings (no credentials, no unfrozen candidates)
- Platform deterministic gate and error diagnostic catalog (global_readonly)
"""
from datetime import datetime, timezone

from fastapi import HTTPException, Query
from sqlalchemy import select

from .design_repair import MAX_REPAIRS, PROTECTED, SAFE_GATES
from .evidence import append_event
from .knowledge_contract import CONTRACT_VERSION, content_digest
from .models import Connection, MetadataProfile
from .studio_plan import VERSIONS, canonical_json
from .versions import PipelineVersion

EXPORT_KINDS = ('metadata_profiles', 'frozen_versions', 'gate_rules')
CATALOG_UPDATED_AT = datetime(2026, 12, 2, 0, 0, 0, tzinfo=timezone.utc)


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    normalized = _utc(value)
    return normalized.isoformat() if normalized is not None else None


def _parse_kinds(raw_kinds: list[str] | None) -> list[str]:
    if not raw_kinds:
        return list(EXPORT_KINDS)
    selected = []
    for entry in raw_kinds:
        for token in entry.split(','):
            name = token.strip()
            if not name:
                continue
            if name not in EXPORT_KINDS:
                raise HTTPException(422, f'不支持的知识导出类别：{name}')
            if name not in selected:
                selected.append(name)
    if not selected:
        raise HTTPException(422, '至少选择一个合法的知识导出类别')
    return selected


def _project_profile_item(connection: Connection, profile: MetadataProfile) -> dict:
    tables = []
    for table in (profile.content or {}).get('tables', []):
        if not isinstance(table, dict) or not isinstance(table.get('name'), str):
            continue
        columns = [
            {key: col[key] for key in ('name', 'type', 'nullable', 'key') if key in col}
            for col in table.get('columns', [])
            if isinstance(col, dict) and isinstance(col.get('name'), str)
        ]
        projected_table = {'name': table['name'], 'columns': columns}
        for stat_key in ('approx_rows', 'approx_bytes', 'statistics_kind'):
            if stat_key in table and table[stat_key] is not None:
                projected_table[stat_key] = table[stat_key]
        tables.append(projected_table)

    payload = {
        'connection_id': connection.id,
        'profile_id': profile.id,
        'name': connection.name,
        'kind': connection.kind,
        'direction': connection.direction,
        'resource_id': connection.resource_id,
        'schema_hash': profile.schema_hash,
        'tables': tables,
    }
    content = canonical_json(payload)
    return {
        'ref_id': f'profile:{profile.id}',
        'export_kind': 'metadata_profiles',
        'source_kind': 'metadata_summary',
        'scope': 'project_scoped',
        'tenant_id': profile.tenant_id,
        'project_id': profile.project_id,
        'updated_at': _iso(profile.created_at),
        'title': f'{connection.kind}:{connection.name} ({connection.direction})',
        'metadata': {
            'connection_id': connection.id,
            'profile_id': profile.id,
            'kind': connection.kind,
            'direction': connection.direction,
            'resource_id': connection.resource_id,
            'schema_hash': profile.schema_hash,
        },
        'payload': payload,
        'content': content,
        'content_sha256': content_digest(content),
    }


def _project_version_item(row: PipelineVersion) -> dict:
    frozen = row.frozen or {}
    payload = {
        'version_id': row.id,
        'name': row.name,
        'candidate_revision': row.candidate_revision,
        'execution_sha256': row.execution_sha256,
        'bundle_sha256': row.bundle_sha256,
        'versions': frozen.get('versions', {}),
        'normalized_plan': frozen.get('normalized_plan', {}),
    }
    content = canonical_json(payload)
    return {
        'ref_id': f'version:{row.id}',
        'export_kind': 'frozen_versions',
        'source_kind': 'frozen_version_example',
        'scope': 'project_scoped',
        'tenant_id': row.tenant_id,
        'project_id': row.project_id,
        'updated_at': _iso(row.created_at),
        'title': f'PipelineVersion:{row.name} (rev {row.candidate_revision})',
        'metadata': {
            'version_id': row.id,
            'candidate_id': row.candidate_id,
            'candidate_revision': row.candidate_revision,
            'execution_sha256': row.execution_sha256,
            'bundle_sha256': row.bundle_sha256,
        },
        'payload': payload,
        'content': content,
        'content_sha256': content_digest(content),
    }


def gate_rule_catalog_items() -> list[dict]:
    """Fixed global_readonly deterministic gate, repair, and diagnostic catalog."""
    entries = [
        {
            'ref_id': 'rule:etl-plan-v1:schema-and-mapping',
            'source_kind': 'engine_rule',
            'title': 'EtlPlan v1 映射、类型兼容与非空质量门禁规则',
            'payload': {
                'compiler_versions': dict(VERSIONS),
                'gates': ['syntax', 'resources', 'tools', 'budget', 'mapping', 'schema', 'quality', 'incremental', 'real_transport_contract'],
                'rules': [
                    'mappings 必须无重复且 100% 覆盖目标表全部字段，operation 当前仅支持 direct',
                    '源与目标类型必须满足确定性兼容矩阵，禁止隐式降精度或未支持转换',
                    '可空源字段映射至非空目标字段时，必须在 quality 中显式声明 not_null 规则',
                    'cleaning 仅允许对非主键文本目标字段执行 trim；filters 仅允许引用已批准的整型或文本源字段',
                    'tools 必须严格等于排序后的 [<source_kind>.read, doris.write]，不授予执行权限',
                ],
            },
        },
        {
            'ref_id': 'rule:etl-plan-v1:budget-and-incremental',
            'source_kind': 'engine_rule',
            'title': 'EtlPlan v1 预算上限、空结果与增量/当前维度规则',
            'payload': {
                'budget_limits': {
                    'max_rows': 100000,
                    'max_bytes': 268435456,
                    'max_seconds': 600,
                    'max_reject_ratio': 0.2,
                    'max_amplification': 2.0,
                },
                'rules': [
                    'allow_empty 默认为 false；允许空表替换必须显式声明并冻结',
                    'bounded_incremental 当前仅支持 MySQL 源的非空 BIGINT UTC 微秒时间列与单整数主键',
                    'current_dimension 仅能与 bounded_incremental 共同使用，且维表必须在源连接资源白名单内',
                ],
            },
        },
        {
            'ref_id': 'playbook:design-repair:bounded-limits',
            'source_kind': 'error_playbook',
            'title': '有限自动修复边界与受保护业务字段约束',
            'payload': {
                'max_repairs': MAX_REPAIRS,
                'safe_gates': sorted(SAFE_GATES),
                'protected_fields': list(PROTECTED),
                'rules': [
                    '自动修复最多尝试 2 次，超限进入 repair_exhausted',
                    '技术修复不得修改 source、target、mappings 字段对、budget、tools、quality、cleaning、filters、allow_empty 或 incremental 业务选择',
                    '涉及业务语义歧义或受保护字段变更时，必须输出中文澄清问题并转入 human_required 人工确认',
                ],
            },
        },
        {
            'ref_id': 'playbook:gate-errors:diagnostics',
            'source_kind': 'error_playbook',
            'title': '确定性门禁与质量规则常见错误码排障手册',
            'payload': {
                'error_codes': {
                    'resource_rejected': '连接、Profile、凭据版本或白名单表不一致；须引用当前项目最新有效 Profile 与白名单表',
                    'tool_not_allowed': 'tools 声明与源类型不匹配；须为 sorted([<source_kind>.read, "doris.write"])',
                    'budget_exceeded': '预算超出上限（max_rows<=100000, max_bytes<=256MiB, max_seconds<=600, 0<=max_reject_ratio<=0.2, max_amplification<=2）',
                    'duplicate_target': '目标字段在 mappings 中重复出现，须保持一对一覆盖',
                    'target_coverage': '目标表存在未映射字段，须补全目标表全部字段映射',
                    'unknown_field': '引用了不存在于所选 MetadataProfile 的源或目标字段',
                    'type_mismatch': '源目标类型不兼容或存在精度损失，须核对目标列类型',
                    'nullability': '可空源列映射到非空目标列缺少 quality.not_null 规则',
                    'quality_invalid': '质量规则未引用已映射目标列、numeric_range 缺少边界或用于非数值列',
                    'current_dimension_requires_incremental': 'current_dimension 必须搭配 mode=bounded_incremental',
                },
            },
        },
    ]
    items = []
    for entry in entries:
        content = canonical_json(entry['payload'])
        items.append({
            'ref_id': entry['ref_id'],
            'export_kind': 'gate_rules',
            'source_kind': entry['source_kind'],
            'scope': 'global_readonly',
            'tenant_id': None,
            'project_id': None,
            'updated_at': _iso(CATALOG_UPDATED_AT),
            'title': entry['title'],
            'metadata': {'compiler_versions': dict(VERSIONS)},
            'payload': entry['payload'],
            'content': content,
            'content_sha256': content_digest(content),
        })
    return items


def build_knowledge_export(db, tenant_id: str, project_id: str, *, kinds: list[str], updated_after: datetime | None = None) -> dict:
    cutoff = _utc(updated_after)
    items = []
    counts = {kind: 0 for kind in kinds}
    latest_ts = cutoff

    def track(ts_iso: str | None):
        nonlocal latest_ts
        if not ts_iso:
            return
        parsed = _utc(datetime.fromisoformat(ts_iso))
        if parsed is not None and (latest_ts is None or parsed > latest_ts):
            latest_ts = parsed

    if 'metadata_profiles' in kinds:
        connections = db.scalars(
            select(Connection)
            .where(Connection.tenant_id == tenant_id, Connection.project_id == project_id)
            .order_by(Connection.created_at, Connection.id)
        ).all()
        for connection in connections:
            latest_profile = db.scalar(
                select(MetadataProfile)
                .where(
                    MetadataProfile.tenant_id == tenant_id,
                    MetadataProfile.project_id == project_id,
                    MetadataProfile.connection_id == connection.id,
                )
                .order_by(MetadataProfile.created_at.desc(), MetadataProfile.id.desc())
                .limit(1)
            )
            if latest_profile is None:
                continue
            profile_ts = _utc(latest_profile.created_at)
            if cutoff is not None and profile_ts is not None and profile_ts <= cutoff:
                continue
            item = _project_profile_item(connection, latest_profile)
            items.append(item)
            counts['metadata_profiles'] += 1
            track(item['updated_at'])

    if 'frozen_versions' in kinds:
        query = select(PipelineVersion).where(
            PipelineVersion.tenant_id == tenant_id,
            PipelineVersion.project_id == project_id,
        )
        if cutoff is not None:
            query = query.where(PipelineVersion.created_at > cutoff)
        versions = db.scalars(query.order_by(PipelineVersion.created_at, PipelineVersion.id)).all()
        for row in versions:
            item = _project_version_item(row)
            items.append(item)
            counts['frozen_versions'] += 1
            track(item['updated_at'])

    if 'gate_rules' in kinds:
        if cutoff is None or CATALOG_UPDATED_AT > cutoff:
            for item in gate_rule_catalog_items():
                items.append(item)
                counts['gate_rules'] += 1
                track(item['updated_at'])

    return {
        'contract_version': CONTRACT_VERSION,
        'tenant_id': tenant_id,
        'project_id': project_id,
        'exported_at': datetime.now(timezone.utc).isoformat(),
        'kinds': kinds,
        'updated_after': _iso(cutoff),
        'next_cursor': _iso(latest_ts),
        'counts': counts,
        'items': items,
    }


def register_knowledge_export_routes(app, Db, Actor, project_scope):
    prefix = '/api/tenants/{tenant_id}/projects/{project_id}/knowledge-exports'

    @app.get(prefix)
    def export_knowledge(
        tenant_id: str,
        project_id: str,
        db: Db,
        actor: Actor,
        kinds: list[str] | None = Query(default=None),
        updated_after: datetime | None = Query(default=None),
    ):
        project_scope(db, actor, tenant_id, project_id)
        selected_kinds = _parse_kinds(kinds)
        result = build_knowledge_export(db, tenant_id, project_id, kinds=selected_kinds, updated_after=updated_after)
        append_event(
            db,
            actor,
            'knowledge.exported',
            {
                'contract_version': CONTRACT_VERSION,
                'kinds': selected_kinds,
                'updated_after': result['updated_after'],
                'counts': result['counts'],
                'total': len(result['items']),
            },
            project_id,
        )
        return result
