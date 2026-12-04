"""Read-only project overview from durable control-plane facts."""
from datetime import datetime, timezone

from sqlalchemy import func, select

from .execution import ExecutionRun
from .models import Connection, EvidenceEvent
from .preparations import ApprovalDecision, Preparation, SLOTS
from .publication import PublishedSnapshot
from .quality_runtime import QualityRun
from .schedules import Schedule
from .studio import Candidate
from .versions import PipelineVersion


def register_overview_routes(app, Db, Actor, project_scope):
    @app.get('/api/tenants/{tenant_id}/projects/{project_id}/overview')
    def overview(tenant_id: str, project_id: str, db: Db, actor: Actor):
        project_scope(db, actor, tenant_id, project_id)

        def scoped(model):
            return (model.tenant_id == tenant_id, model.project_id == project_id)

        counts = {name: db.scalar(select(func.count()).select_from(model).where(*scoped(model)))
                  for name, model in [('connections', Connection), ('candidates', Candidate),
                      ('versions', PipelineVersion), ('preparations', Preparation),
                      ('runs', ExecutionRun), ('schedules', Schedule), ('evidence_events', EvidenceEvent)]}
        run_ids = select(ExecutionRun.id).where(*scoped(ExecutionRun))
        counts['published_snapshots'] = db.scalar(select(func.count()).select_from(PublishedSnapshot)
                                                  .where(PublishedSnapshot.run_id.in_(run_ids)))
        states = dict(db.execute(select(ExecutionRun.status, func.count()).where(*scoped(ExecutionRun))
                                 .group_by(ExecutionRun.status)).all())
        reports = db.scalars(select(QualityRun.report).where(QualityRun.run_id.in_(run_ids),
                                                            QualityRun.finalized.is_(True))).all()
        quality = {'finalized': len(reports), 'publishable': sum(report is not None and report.get('publication_veto') is False
                                                         for report in reports),
                   'vetoed': sum(report is not None and report.get('publication_veto') is True for report in reports)}
        active_run_preparations = select(ExecutionRun.preparation_id).where(*scoped(ExecutionRun))
        pending_preparations = db.scalars(select(Preparation).where(*scoped(Preparation),
            Preparation.expires_at > datetime.now(timezone.utc),
            Preparation.id.not_in(active_run_preparations))).all()
        pending_approvals = 0
        for preparation in pending_preparations:
            if preparation.risk_level not in ('P1', 'P2'):
                continue
            decisions = list(db.scalars(select(ApprovalDecision).where(
                ApprovalDecision.tenant_id == tenant_id, ApprovalDecision.project_id == project_id,
                ApprovalDecision.preparation_id == preparation.id)))
            approved_slots = {decision.slot for decision in decisions if decision.decision == 'approve'}
            if not any(decision.decision == 'reject' for decision in decisions):
                pending_approvals += len(set(SLOTS) - approved_slots)
        publish_runs = select(ExecutionRun.status).join(Preparation, Preparation.id == ExecutionRun.preparation_id).where(
            *scoped(ExecutionRun), Preparation.tool == 'pipeline.publish')
        publish_rows = publish_runs.subquery()
        publish_states = dict(db.execute(select(publish_rows.c.status, func.count())
            .group_by(publish_rows.c.status)).all())
        terminal_statuses = ('published', 'rolled_back', 'failed', 'denied', 'blocked_target', 'cancelled',
                             'terminated', 'cleaned', 'supervision_unavailable', 'source_parse_failed')
        terminal_count = sum(publish_states.get(status, 0) for status in terminal_statuses)
        success_count = publish_states.get('published', 0) + publish_states.get('rolled_back', 0)
        success_rate = success_count / terminal_count if terminal_count else None
        resource_rows = db.execute(select(Connection.kind, Connection.direction, func.count())
            .where(*scoped(Connection)).group_by(Connection.kind, Connection.direction)).all()
        resource_distribution = {f'{kind}:{direction}': count for kind, direction, count in resource_rows}
        recent = db.scalars(select(ExecutionRun).where(*scoped(ExecutionRun))
                            .order_by(ExecutionRun.accepted_at.desc(), ExecutionRun.id).limit(10)).all()
        return {'project_id': project_id, 'observed_at': datetime.now(timezone.utc),
                'counts': counts, 'run_states': states, 'quality': quality,
                 'pending_approval_gates': pending_approvals,
                 'run_success_rate': {'numerator': success_count, 'denominator': terminal_count,
                                      'value': success_rate},
                 'resource_distribution': resource_distribution,
                'recent_runs': [{key: getattr(row, key) for key in
                                 ('id', 'status', 'engine_job_id', 'accepted_at')} for row in recent]}
