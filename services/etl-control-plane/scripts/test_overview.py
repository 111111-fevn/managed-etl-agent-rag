"""One public overview contract: persisted facts, scoped joins, no synthetic totals."""
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Annotated
import unittest

os.environ.setdefault('DATABASE_URL', 'postgresql+psycopg://unused:unused@localhost/unused')
os.environ.setdefault('REDIS_URL', 'redis://localhost:6379/0')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from app.overview import register_overview_routes
from app.execution import ExecutionRun
from app.models import Connection, EvidenceEvent
from app.preparations import ApprovalDecision, Preparation
from app.publication import PublishedSnapshot
from app.quality_runtime import QualityRun
from app.schedules import Schedule
from app.studio import Candidate
from app.versions import PipelineVersion
from datetime import datetime, timezone, timedelta


class OverviewContract(unittest.TestCase):
    def test_project_overview_reads_persisted_facts_and_excludes_other_projects(self):
        engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
        models = (Connection, EvidenceEvent, Preparation, ApprovalDecision, PublishedSnapshot, QualityRun,
                  Schedule, Candidate, PipelineVersion, ExecutionRun)
        for model in models:
            model.__table__.create(engine)
        now = datetime.now(timezone.utc)
        with Session(engine) as db, db.begin():
            for run_id, project_id, status in [('published-run', 'project', 'published'),
                                                ('other-run', 'other-project', 'failed'),
                                                ('parse-failure', 'project', 'source_parse_failed'),
                                                ('rolled-back', 'project', 'rolled_back')]:
                prep_id = f'{run_id}-preparation'
                db.add(Preparation(id=prep_id, tenant_id='tenant', project_id=project_id, maker_id='maker',
                    version_id='version', tool='pipeline.publish', environment='local', risk_level='P1',
                    frozen={}, frozen_sha256='f'*64, created_at=now, expires_at=now+timedelta(hours=1)))
                db.add(ExecutionRun(id=run_id, tenant_id='tenant', project_id=project_id,
                    preparation_id=prep_id, subject='operator', status=status,
                    accepted_at=now + timedelta(microseconds=1 if run_id == 'published-run' else 0)))
                if run_id == 'published-run':
                    db.add(QualityRun(run_id=run_id, contract={}, contract_sha256='a'*64,
                        finalized=True, report={'publication_veto': False}))
                    db.add(PublishedSnapshot(id=run_id, intent_id=run_id, run_id=run_id,
                        target_key=run_id, identities={}, confirmed_at=now, retain_until=now+timedelta(days=7)))
            for slot, checker in [('data', 'data-checker'), ('security', 'security-checker')]:
                db.add(ApprovalDecision(id=f'publish-{slot}', tenant_id='tenant', project_id='project',
                    preparation_id='published-run-preparation', slot=slot, checker_id=checker, checker_name=checker,
                    decision='approve', decided_at=now, frozen_sha256='f'*64))
            db.add(Preparation(id='pending', tenant_id='tenant', project_id='project', maker_id='maker',
                version_id='version', tool='pipeline.publish', environment='local', risk_level='P1',
                frozen={}, frozen_sha256='f'*64, created_at=now, expires_at=now+timedelta(hours=1)))
            db.add(ApprovalDecision(id='pending-data', tenant_id='tenant', project_id='project',
                preparation_id='pending', slot='data', checker_id='data-checker', checker_name='Data checker',
                decision='approve', decided_at=now, frozen_sha256='f'*64))
            db.add(Preparation(id='pending-trial', tenant_id='tenant', project_id='project', maker_id='maker',
                version_id='version', tool='pipeline.trial', environment='local', risk_level='P2',
                frozen={}, frozen_sha256='f'*64, created_at=now, expires_at=now+timedelta(hours=1)))
            db.add(Preparation(id='rejected', tenant_id='tenant', project_id='other-project', maker_id='maker',
                version_id='version', tool='pipeline.publish', environment='local', risk_level='P1',
                frozen={}, frozen_sha256='f'*64, created_at=now, expires_at=now+timedelta(hours=1)))
            db.add(ApprovalDecision(id='reject-decision', tenant_id='tenant', project_id='other-project',
                preparation_id='rejected', slot='data', checker_id='checker', checker_name='Checker',
                decision='reject', decided_at=now, frozen_sha256='f'*64))
            db.add(Connection(id='mysql-source', tenant_id='tenant', project_id='project', name='source',
                resource_id='mysql-source', kind='mysql', direction='source', resource_fingerprint='a'*64,
                secret_reference_id='secret', secret_version=1, status='ready'))
            db.add(Candidate(id='candidate', tenant_id='tenant', project_id='project', owner_id='maker',
                name='订单清洗', plan={}, assessment={}))
        app = FastAPI()
        def database():
            with Session(engine) as db:
                yield db
        def actor():
            return SimpleNamespace(tenant_id='tenant')
        def scope(db, actor, tenant_id, project_id):
            if tenant_id != actor.tenant_id or project_id != 'project':
                raise HTTPException(403)
        register_overview_routes(app, Annotated[Session, Depends(database)],
                                 Annotated[object, Depends(actor)], scope)
        with TestClient(app) as client:
            result = client.get('/api/tenants/tenant/projects/project/overview')
            self.assertEqual(result.status_code, 200)
            facts = result.json()
            self.assertEqual(facts['counts']['candidates'], 1)
            self.assertEqual(facts['counts']['runs'], 3)
            self.assertEqual(facts['run_states'], {'published': 1, 'rolled_back': 1, 'source_parse_failed': 1})
            self.assertEqual(facts['quality'], {'finalized': 1, 'publishable': 1, 'vetoed': 0})
            self.assertEqual(facts['counts']['published_snapshots'], 1)
            self.assertEqual(facts['pending_approval_gates'], 3)
            self.assertEqual(facts['run_success_rate'], {'numerator': 2, 'denominator': 3, 'value': 0.6666666666666666})
            self.assertEqual(facts['resource_distribution'], {'mysql:source': 1})
            self.assertEqual(facts['recent_runs'][0]['id'], 'published-run')
            with Session(engine) as db, db.begin():
                db.get(ExecutionRun, 'published-run').status = 'queued'
                db.get(ExecutionRun, 'parse-failure').status = 'queued'
                db.get(ExecutionRun, 'rolled-back').status = 'queued'
            empty_rate = client.get('/api/tenants/tenant/projects/project/overview').json()['run_success_rate']
            self.assertEqual(empty_rate, {'numerator': 0, 'denominator': 0, 'value': None})
            self.assertEqual(client.get('/api/tenants/tenant/projects/other-project/overview').status_code, 403)
        engine.dispose()


if __name__ == '__main__':
    unittest.main()
