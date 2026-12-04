"""Small core contracts only; no L2 qualification or running service required."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
os.environ.setdefault('DATABASE_URL', 'postgresql+psycopg://fixture:fixture@127.0.0.1:1/fixture')

from app.connector_policy import fingerprint
from app.csv_execution import RECORD_ID, cleanup_csv, stage_csv
from app.csv_probe import SourceParseFailure, inspect_csv
from app.csv_storage import save_csv
from app.real_contract import real_execution_contract
from app.real_job import ingress_job_request
from app.source_diagnostics import persist_parse_failure


class SourceContracts(unittest.TestCase):
    def facts(self, kind, resource, schema):
        target = {'name': 'output', 'columns': [{'name': 'value', 'type': 'varchar(100)', 'nullable': True}]}
        plan = {'mode': 'bounded_full', 'tools': [kind + '.read', 'doris.write'],
                'source': {'table': 'data'}, 'target': {'table': 'output'},
                'mappings': [{'source': 'value', 'target': 'value'}], 'quality': []}
        return {'plan': plan, 'source': {'schema': schema, 'resource_fingerprint': fingerprint(resource)},
                'target': {'schema': target}, 'runtime_supervision_contract': {'max_rows': 10},
                'real_execution_contract': real_execution_contract(plan, schema, target)}

    def test_postgres_uses_frozen_schema_and_bounded_jdbc(self):
        resource = {'kind': 'postgresql', 'host': 'postgresql', 'port': 5432, 'database': 'source_db',
                    'schema': 'business', 'tables': ['data'], 'username': 'reader'}
        schema = {'name': 'data', 'columns': [{'name': 'id', 'type': 'bigint', 'nullable': False, 'key': 'PRI'},
                  {'name': 'value', 'type': 'character varying(100)', 'nullable': True}]}
        facts = self.facts('postgresql', resource, schema)
        job, primary = ingress_job_request('command-24', facts, resource, 'synthetic', 'http://ingress:8090', 'x' * 32)
        self.assertEqual(primary, ('id',))
        self.assertEqual(job['source'][0]['query'], 'SELECT "id","value" FROM "business"."data" LIMIT 11')
        self.assertEqual(job['source'][0]['driver'], 'org.postgresql.Driver')
        self.assertEqual(job['env']['job.retry.times'], 0)

    def test_csv_complete_preprocess_identity_null_and_parse_veto(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as folder:
            resource = {'kind': 'csv', 'root': folder, 'execution_root': folder + '/private',
                        'engine_execution_root': '/run/identity/real/csv', 'tables': ['data']}
            data = 'value\n"中文,值"\n""\n"中文,值"\n'.encode()
            connection = SimpleNamespace(tenant_id='tenant', project_id='project', storage_id='source',
                source_bytes=len(data), source_sha256=hashlib.sha256(data).hexdigest())
            save_csv(resource, connection, data)
            schema = inspect_csv(data, 'csv:source')['tables'][0]
            self.assertEqual(schema['columns'][0]['type'], 'varchar(10)')
            asset = {'managed_file': {'storage_id': 'source', 'source_ref': 'csv:source',
                     'bytes': len(data), 'sha256': connection.source_sha256}}
            staged = stage_csv(resource, asset, 'tenant', 'project', 'command-24')
            records = [json.loads(line) for line in (Path(folder) / 'private/tenant/project/command-24.jsonl').read_text(encoding='utf-8').splitlines()]
            self.assertEqual([row[RECORD_ID] for row in records], [1, 2, 3])
            self.assertIsNone(records[1]['value'])
            facts = self.facts('csv', resource, schema)
            facts['source'].update(asset)
            job, primary = ingress_job_request('command-24', facts, resource, None, 'http://ingress:8090', 'x' * 32, staged_csv=staged)
            self.assertEqual(job['source'][0]['plugin_name'], 'LocalFile')
            self.assertEqual(primary, (RECORD_ID,))
            cleanup_csv(resource, 'tenant', 'project', 'command-24')
            self.assertFalse((Path(folder) / 'private/tenant/project/command-24.jsonl').exists())
            for damaged in (b'value\n"unclosed', b'value\n\xff', b'value\na,b\n'):
                with self.subTest(damaged=damaged), self.assertRaises(SourceParseFailure):
                    inspect_csv(damaged, 'csv:source')
            class DB:
                row = None
                def get(self, *args): return None
                def add(self, row): self.row = row
            db = DB()
            report = persist_parse_failure(db, 'run-24', asset,
                SourceParseFailure('csv:source', 2, 1, '引号未闭合，无法完整读取').detail())
            self.assertTrue(report['publication_veto'])
            self.assertIsNone(report['source_read'])
            self.assertIsNone(report['parsed'])
            self.assertEqual(report['rejected'], 0)
            self.assertTrue(db.row.finalized)


if __name__ == '__main__':
    unittest.main()
