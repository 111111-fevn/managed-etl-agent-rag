"""T06 deep recovery through the same public HTTP boundary and the real platform.

Four vertical scenarios, each controlled by the fewest possible injectable seams:
  A. restart takeover across both publish crash windows, with no re-encode;
  B. lease fencing, heartbeat refusal, task-guard takeover, bounded backoff and budget;
  C. UNKNOWN receipts stay uncertain until an authorized adjudication decides them;
  D. cancel versus the durable publishing intent is one serialized decision.
The local TEI endpoint does not support status queries, so scenario C simulates an
uncertain receipt at the durable protocol boundary instead of posing as a real one.
"""
import pytest
from fastapi.testclient import TestClient

from knowledge_platform.db import connect
from knowledge_platform.knowledge.index import SourceIndex, task_guard
from knowledge_platform.knowledge.worker import ImportWorker
from test_knowledge_http import settings, admin, upload
from test_knowledge_permissions import member


def grant(admin, document_id):
    row = next(r for r in admin.get("/api/documents?view=manage").json()["items"] if r["id"] == document_id)
    assert admin.put(f"/api/documents/{document_id}/acl",
                     json={"revision": row["revision"], "global": True}).status_code == 200


def operation_of(settings, task_id):
    with connect(settings) as db:
        return db.execute("SELECT * FROM knowledge_publish_operations WHERE task_id=%s", (task_id,)).fetchone()


def snapshot_published(settings, snapshot_id):
    with connect(settings) as db:
        row = db.execute("SELECT published_at FROM retrieval.snapshots WHERE knowledge_base_id='default' AND snapshot_id=%s",
                         (snapshot_id,)).fetchone()
    return row["published_at"] if row else None


def active_snapshot(settings):
    with connect(settings) as db:
        return db.execute("SELECT active_snapshot_id FROM knowledge_bases WHERE id='default'").fetchone()["active_snapshot_id"]


def revision_of(settings, document_id):
    with connect(settings) as db:
        return db.execute("SELECT revision FROM knowledge_documents WHERE id=%s", (document_id,)).fetchone()["revision"]


def managers_of(settings, document_id):
    with connect(settings) as db:
        return [r["user_id"] for r in db.execute("SELECT user_id FROM knowledge_document_managers WHERE document_id=%s",
                                                 (document_id,)).fetchall()]


def assign_manager(admin, settings, document_id, user_id):
    """Keep the existing managers so the admin stays able to manage the document."""
    result = admin.put(f"/api/documents/{document_id}/managers",
                       json={"revision": revision_of(settings, document_id),
                             "manager_ids": [*managers_of(settings, document_id), user_id]})
    assert result.status_code == 200, result.text


def expire_lease(settings, task_id):
    with connect(settings) as db:
        db.execute("UPDATE knowledge_import_tasks SET lease_expires_at=now()-interval '1 second' WHERE id=%s", (task_id,))


def clear_backoff(settings, task_id):
    with connect(settings) as db:
        db.execute("UPDATE knowledge_import_tasks SET next_run_at=now()-interval '1 second' WHERE id=%s", (task_id,))


def counting(settings, base=SourceIndex):
    """A worker that counts provider requests; the real TEI path is otherwise untouched."""
    class Counting(base):
        def __init__(self):
            super().__init__(settings)
            self.sends = 0

        def index_document(self, records, adapter, **kwargs):
            original = adapter.embed_request

            def counted(request, *, remaining=None):
                self.sends += 1
                return original(request, remaining=remaining)

            adapter.embed_request = counted
            return super().index_document(records, adapter, **kwargs)

    worker = ImportWorker(settings)
    worker.index = Counting()
    return worker


def sent(worker):
    """Provider requests this worker actually sent; every other path must stay at zero."""
    return worker.index.sends


def test_restart_takeover_completes_only_the_permitted_publication_without_resending(admin, settings):
    first = upload(admin, "退款型号 AX-100 必须七天内提交。", "first.txt").json()["items"][0]
    grant(admin, first["document_id"])
    assert ImportWorker(settings).run_once(task_id=first["id"])

    # Crash between the durable publishing intent and the source publish.
    second = upload(admin, "清关需要商业发票和装箱单。", "second.txt").json()["items"][0]
    grant(admin, second["document_id"])

    class CrashBeforeSourcePublish(SourceIndex):
        def _finish_operation(self, guard, operation):
            raise RuntimeError("injected_crash_before_source_publish")

    interrupted = counting(settings, CrashBeforeSourcePublish)
    assert interrupted.run_once(task_id=second["id"])
    assert sent(interrupted) == 1
    operation = operation_of(settings, second["id"])
    assert operation["state"] == "publishing"
    assert snapshot_published(settings, operation["target_snapshot_id"]) is None
    assert admin.get(f"/api/tasks/{second['id']}").json()["status"] == "indexing"
    assert admin.get(f"/api/documents/{second['document_id']}").status_code == 404
    assert "AX-100" in admin.get(f"/api/documents/{first['document_id']}").json()["content"]

    # Restart: the same operation, target and manifest; already-permitted work is not resent.
    restarted = counting(settings)
    assert restarted.run_once(task_id=second["id"])
    assert sent(restarted) == 0
    settled = operation_of(settings, second["id"])
    assert settled["target_snapshot_id"] == operation["target_snapshot_id"]
    assert settled["manifest"] == operation["manifest"]
    assert settled["state"] == "finalized"
    assert snapshot_published(settings, settled["target_snapshot_id"]) is not None
    assert admin.get(f"/api/tasks/{second['id']}").json()["status"] == "ready"
    assert "清关" in admin.get(f"/api/documents/{second['document_id']}").json()["content"]
    assert "AX-100" in admin.get(f"/api/documents/{first['document_id']}").json()["content"]

    # Crash between the source publish and the platform finalize.
    third = upload(admin, "增值税发票须注明纳税人识别号。", "third.txt").json()["items"][0]
    grant(admin, third["document_id"])

    class CrashAfterSourcePublish(SourceIndex):
        def finalize_operation(self, guard, operation):
            raise RuntimeError("injected_crash_after_source_publish")

    interrupted = counting(settings, CrashAfterSourcePublish)
    assert interrupted.run_once(task_id=third["id"])
    assert sent(interrupted) == 1
    operation = operation_of(settings, third["id"])
    assert operation["state"] == "publishing"
    assert snapshot_published(settings, operation["target_snapshot_id"]) is not None
    assert admin.get(f"/api/tasks/{third['id']}").json()["status"] == "indexing"
    assert admin.get(f"/api/documents/{third['document_id']}").status_code == 404

    restarted = counting(settings)
    assert restarted.run_once(task_id=third["id"])
    assert sent(restarted) == 0
    assert operation_of(settings, third["id"])["target_snapshot_id"] == operation["target_snapshot_id"]
    assert admin.get(f"/api/tasks/{third['id']}").json()["status"] == "ready"
    assert "纳税人识别号" in admin.get(f"/api/documents/{third['document_id']}").json()["content"]


def test_expired_lease_is_fenced_and_the_guard_orders_takeover_before_bounded_backoff(admin, settings):
    task = upload(admin, "租约 fencing 用的简短文本。", "lease.txt").json()["items"][0]
    grant(admin, task["document_id"])
    worker = ImportWorker(settings)
    claimed = worker.claim(task["id"])
    assert claimed["attempt"] == 1 and claimed["lease_owner"] == worker.owner

    # The lease expires while the executor is still inside its work.
    expire_lease(settings, task["id"])
    with pytest.raises(RuntimeError, match="task_lease_lost"):
        worker.fence(claimed, checkpoint={"stale_worker": True})
    stored = worker.load_task(task["id"])
    assert "stale_worker" not in (stored["checkpoint"] or {})
    assert stored["attempt"] == 1

    # A live task guard means the old executor still holds it: no parallel takeover.
    with task_guard(settings, task["id"]):
        assert ImportWorker(settings).run_once(task_id=task["id"]) is False
    # Once drained, the next worker takes over with a fresh token.
    takeover = ImportWorker(settings).claim(task["id"])
    assert takeover["attempt"] == 2 and takeover["lease_token"] != claimed["lease_token"]
    assert worker.claim(task["id"]) is None

    # A failed execution arms the bounded backoff and finally the attempt budget.
    class AlwaysFails(SourceIndex):
        def index_document(self, *args, **kwargs):
            raise RuntimeError("embedding_failed")

    failing = ImportWorker(settings)
    failing.index = AlwaysFails(settings)
    expire_lease(settings, task["id"])  # the takeover executor stopped without renewing
    assert failing.run_once(task_id=task["id"])
    stored = failing.load_task(task["id"])
    assert stored["status"] == "failed" and stored["next_run_at"] is not None
    assert failing.run_once(task_id=task["id"]) is False
    clear_backoff(settings, task["id"])
    assert failing.run_once(task_id=task["id"]) is False
    assert failing.load_task(task["id"])["attempt"] == 3


@pytest.mark.parametrize("boundary", ["before_send", "before_publish"])
def test_retry_of_a_local_failure_reuses_known_source_state_and_is_idempotent(admin, settings, boundary):
    task = upload(admin, "尚未发送请求的本地故障。", "local-failure.txt").json()["items"][0]
    grant(admin, task["document_id"])

    class LocalFailure(SourceIndex):
        def index_document(self, *args, **kwargs):
            if boundary == "before_send":
                raise RuntimeError("injected_local_failure_before_send")
            return super().index_document(*args, **kwargs)

        def publish_operation(self, *args, **kwargs):
            raise RuntimeError("injected_local_failure_before_publish")

    failing = counting(settings, LocalFailure)
    assert failing.run_once(task_id=task["id"])
    assert sent(failing) == (0 if boundary == "before_send" else 1)
    retried = admin.post(f"/api/tasks/{task['id']}/retry", json={})
    assert retried.status_code == 200, retried.text
    assert admin.post(f"/api/tasks/{task['id']}/retry", json={}).status_code == 409
    assert counting(settings).run_once(task_id=task["id"]) is False
    clear_backoff(settings, task["id"])
    recovered = counting(settings)
    assert recovered.run_once(task_id=task["id"])
    assert sent(recovered) == (1 if boundary == "before_send" else 0)
    assert admin.get(f"/api/tasks/{task['id']}").json()["status"] == "ready"


@pytest.mark.parametrize("exhausted", ["deadline", "attempt"])
def test_restart_safely_terminates_work_that_cannot_be_claimed_again(admin, settings, exhausted):
    task = upload(admin, "领取后进程中断，预算耗尽时必须明确失败。", "budget.txt").json()["items"][0]
    worker = counting(settings)
    assert worker.claim(task["id"])
    with connect(settings) as db:
        db.execute("UPDATE knowledge_import_tasks SET lease_expires_at=now()-interval '1 second' WHERE id=%s", (task["id"],))
        if exhausted == "deadline":
            db.execute("UPDATE knowledge_import_tasks SET deadline_at=now()-interval '1 second' WHERE id=%s", (task["id"],))
        else:
            db.execute("UPDATE knowledge_import_tasks SET attempt=%s WHERE id=%s", (settings.knowledge_max_attempts, task["id"]))
    assert worker.run_once(task_id=task["id"]) is False
    view = admin.get(f"/api/tasks/{task['id']}").json()
    assert view["status"] == view["stage"] == "failed"
    assert view["error_code"] == ("task_deadline_exceeded" if exhausted == "deadline" else "task_attempt_budget_exceeded")
    assert sent(worker) == 0
    assert admin.post(f"/api/tasks/{task['id']}/retry", json={}).status_code == 409
    assert admin.get(f"/api/documents/{task['document_id']}").status_code == 404


@pytest.mark.parametrize('exhausted,decision', [('deadline', 'failed'), ('attempt', 'failed'),
                                                ('deadline', 'retryable'), ('attempt', 'retryable')])
def test_live_unknown_keeps_adjudication_after_budget_and_lease_exhaustion(admin, settings, exhausted, decision):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from knowledge_platform.models import get_published_embedding_profiles
    task = upload(admin, '预算耗尽不能证明外部调用没有计费。', 'live-unknown.txt').json()['items'][0]
    entered, release = Event(), Event()

    class ReceiptLoss(SourceIndex):
        def index_document(self, records, adapter, **kwargs):
            def lose(request_id, receipt):
                entered.set()
                assert release.wait(20), 'receipt test did not release the live call'
                raise RuntimeError('injected_live_receipt_loss')
            adapter.receipt_sink = lose
            return super().index_document(records, adapter, **kwargs)

    worker = counting(settings, ReceiptLoss)
    with ThreadPoolExecutor(max_workers=1) as pool:
        execution = pool.submit(worker.run_once, task_id=task['id'])
        try:
            assert entered.wait(15), 'real TEI did not reach the receipt boundary'
            with connect(settings) as db:
                if exhausted == 'deadline':
                    db.execute("UPDATE knowledge_import_tasks SET deadline_at=now()-interval '1 second' WHERE id=%s", (task['id'],))
                else:
                    db.execute('UPDATE knowledge_import_tasks SET attempt=%s WHERE id=%s', (settings.knowledge_max_attempts, task['id']))
            expire_lease(settings, task['id'])
            original = worker.load_task(task['id'])
            assert counting(settings).run_once(task_id=task['id']) is False
            live = admin.get(f"/api/tasks/{task['id']}").json()
            assert live['status'] == 'embedding' and live['recovery_state'] == 'none'
            assert admin.post(f"/api/tasks/{task['id']}/adjudicate", json={'state': 'failed', 'reason': '仍有活执行者'}).status_code == 409
            with connect(settings) as db:
                assert original['profile_fingerprint'] in get_published_embedding_profiles(db)
        finally:
            release.set()
            assert execution.result(timeout=15)
    drained = counting(settings)
    assert drained.run_once(task_id=task['id']) is False
    view = admin.get(f"/api/tasks/{task['id']}").json()
    assert view['status'] == 'failed' and view['recovery_state'] == 'awaiting_adjudication'
    assert admin.post(f"/api/tasks/{task['id']}/retry", json={}).status_code == 409
    with connect(settings) as db:
        assert original['profile_fingerprint'] in get_published_embedding_profiles(db)
    result = admin.post(f"/api/tasks/{task['id']}/adjudicate", json={'state': decision, 'reason': '提供方日志确认原请求未执行，保留原预算'})
    assert result.status_code == 200, result.text
    assert result.json()['status'] == 'failed'
    assert result.json()['next_run_at'] is None
    stored = worker.load_task(task['id'])
    assert (stored['deadline_at'], stored['attempt']) == (original['deadline_at'], original['attempt'])
    assert counting(settings).run_once(task_id=task['id']) is False
    assert admin.post(f"/api/tasks/{task['id']}/retry", json={}).status_code == 409
    assert sent(worker) == 1 and sent(drained) == 0
    assert operation_of(settings, task['id']) is None
    assert admin.get(f"/api/documents/{task['document_id']}").status_code == 404


def test_unknown_receipt_waits_for_authorized_adjudication_and_never_resends_itself(admin, settings):
    task = upload(admin, "计费后回执丢失的真实请求。", "unknown.txt").json()["items"][0]
    grant(admin, task["document_id"])
    seen = []

    def receipt_failure(request_id, receipt):
        seen.append(request_id)
        raise RuntimeError("injected_receipt_storage_failure")

    class FailingReceipt(SourceIndex):
        def index_document(self, records, adapter, **kwargs):
            adapter.receipt_sink = receipt_failure
            return super().index_document(records, adapter, **kwargs)

    worker = counting(settings, FailingReceipt)
    assert worker.run_once(task_id=task["id"])
    assert sent(worker) == 1 and len(seen) == 1
    view = admin.get(f"/api/tasks/{task['id']}").json()
    assert (view["status"], view["recovery_state"], view["error_code"]) == ("failed", "awaiting_adjudication", "embedding_unknown")
    assert view["error_message"] == "模型请求结果尚未确定，等待安全处理"
    assert "Traceback" not in view["error_message"] and "injected_receipt" not in view["error_message"]

    # Restart and repeated retries add no provider request.
    for _ in range(3):
        assert admin.post(f"/api/tasks/{task['id']}/retry", json={}).status_code == 409
    assert counting(settings).run_once(task_id=task["id"]) is False
    assert len(seen) == 1

    # A still-valid lease means the old executor may be running: adjudication waits.
    with connect(settings) as db:
        db.execute("""UPDATE knowledge_import_tasks SET lease_owner='stalled',lease_token='stalled',
            lease_expires_at=now()+interval '60 seconds' WHERE id=%s""", (task["id"],))
    assert admin.post(f"/api/tasks/{task['id']}/adjudicate", json={"state": "failed", "reason": "等待证据"}).status_code == 409
    with connect(settings) as db:
        db.execute("UPDATE knowledge_import_tasks SET lease_owner=NULL,lease_token=NULL,lease_expires_at=now() WHERE id=%s",
                   (task["id"],))
    stranger, _ = member(admin, settings, ["knowledge:read"])
    assert stranger.post(f"/api/tasks/{task['id']}/adjudicate", json={"state": "failed", "reason": "越权裁决"}).status_code == 403
    assert admin.post(f"/api/tasks/{task['id']}/adjudicate", json={"state": "succeeded", "reason": "没有这个选项"}).status_code == 422
    stranger.close()

    # Safe abandonment: failed, never published, never resurrected.
    abandoned = admin.post(f"/api/tasks/{task['id']}/adjudicate",
                           json={"state": "failed", "reason": "提供方日志确认该批次未计费，安全放弃"})
    assert abandoned.status_code == 200, abandoned.text
    assert abandoned.json()["recovery_state"] == "adjudicated_failed" and abandoned.json()["status"] == "failed"
    assert admin.get(f"/api/documents/{task['document_id']}").status_code == 404
    assert admin.post(f"/api/tasks/{task['id']}/retry", json={}).status_code == 409
    assert admin.post(f"/api/tasks/{task['id']}/adjudicate", json={"state": "retryable", "reason": "重复裁决"}).status_code == 409
    assert counting(settings).run_once(task_id=task["id"]) is False
    assert len(seen) == 1


def test_cancel_during_uncertain_external_work_retains_the_dependency_and_never_publishes(admin, settings):
    from knowledge_platform.models import get_published_embedding_profiles

    task = upload(admin, "取消不代表外部计费结果已经确定。", "cancel-unknown.txt").json()["items"][0]

    class CancelWithReceiptLoss(SourceIndex):
        def index_document(self, records, adapter, **kwargs):
            def cancel_then_lose(request_id, receipt):
                response = admin.post(f"/api/tasks/{task['id']}/cancel", json={})
                assert response.status_code == 200, response.text
                raise RuntimeError("injected_receipt_loss_after_cancel")
            adapter.receipt_sink = cancel_then_lose
            return super().index_document(records, adapter, **kwargs)

    worker = counting(settings, CancelWithReceiptLoss)
    assert worker.run_once(task_id=task["id"])
    assert sent(worker) == 1
    stored = worker.load_task(task["id"])
    assert stored["status"] == "cancelled" and stored["checkpoint"]["embedding_request_started"] is True
    with connect(settings) as db:
        assert stored["profile_fingerprint"] in get_published_embedding_profiles(db)
    assert counting(settings).run_once(task_id=task["id"]) is False
    assert operation_of(settings, task["id"]) is None
    assert admin.get(f"/api/documents/{task['document_id']}").status_code == 404


def test_retryable_adjudication_allows_exactly_one_bounded_recovery(admin, settings):
    task = upload(admin, "可重试裁决恢复的第二篇真实请求。", "retryable.txt").json()["items"][0]
    grant(admin, task["document_id"])
    seen = []

    def receipt_failure(request_id, receipt):
        seen.append(request_id)
        raise RuntimeError("injected_receipt_storage_failure")

    class FailingReceipt(SourceIndex):
        def index_document(self, records, adapter, **kwargs):
            adapter.receipt_sink = receipt_failure
            return super().index_document(records, adapter, **kwargs)

    assert counting(settings, FailingReceipt).run_once(task_id=task["id"])
    assert len(seen) == 1
    decided = admin.post(f"/api/tasks/{task['id']}/adjudicate",
                         json={"state": "retryable", "reason": "提供方日志证明该批次从未执行"})
    assert decided.status_code == 200, decided.text
    view = decided.json()
    assert view["recovery_state"] == "retryable" and view["status"] == "embedding" and view["next_run_at"] is not None

    assert counting(settings).run_once(task_id=task["id"]) is False  # bounded backoff
    clear_backoff(settings, task["id"])
    recovered = counting(settings)
    assert recovered.run_once(task_id=task["id"])
    assert sent(recovered) == 1  # exactly one recovery send for the whole batch
    assert len(seen) == 1
    assert admin.get(f"/api/tasks/{task['id']}").json()["status"] == "ready"
    assert "可重试裁决恢复" in admin.get(f"/api/documents/{task['document_id']}").json()["content"]


def test_partial_adjudication_resumes_the_durable_intent_after_a_crash(admin, settings, monkeypatch):
    task = upload(admin, "多切片恢复测试。" * 100, "partial.txt").json()["items"][0]

    class LosingReceipt(SourceIndex):
        def index_document(self, records, adapter, **kwargs):
            def lose(request_id, receipt):
                raise RuntimeError("injected_receipt_loss")
            adapter.receipt_sink = lose
            return super().index_document(records, adapter, **kwargs)

    worker = counting(settings, LosingReceipt)
    assert worker.run_once(task_id=task["id"])
    assert sent(worker) == 2
    original = SourceIndex.adjudicate_requests

    def crash_after_one(self, records, adapter, **kwargs):
        assert len(kwargs["attempt_ids"]) > 1
        original(self, records, adapter, **{**kwargs, "attempt_ids": {min(kwargs["attempt_ids"])}})
        raise RuntimeError("injected_partial_adjudication")

    body = {"state": "failed", "reason": "结果与费用未知，安全放弃重发"}
    with monkeypatch.context() as patch:
        patch.setattr(SourceIndex, "adjudicate_requests", crash_after_one)
        with pytest.raises(RuntimeError, match="injected_partial_adjudication"):
            admin.post(f"/api/tasks/{task['id']}/adjudicate", json=body)
    resumed = admin.post(f"/api/tasks/{task['id']}/adjudicate", json=body)
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["recovery_state"] == "adjudicated_failed"
    assert counting(settings).run_once(task_id=task["id"]) is False
    assert admin.get(f"/api/documents/{task['document_id']}").status_code == 404


def test_cancel_and_publishing_intent_are_one_serialized_decision_under_current_authorization(admin, settings):
    base = upload(admin, "基准文本 AX-100。", "base.txt").json()["items"][0]
    grant(admin, base["document_id"])
    assert ImportWorker(settings).run_once(task_id=base["id"])
    active_before = active_snapshot(settings)

    # Cancel lands before the publishing intent commits: the operation is never created.
    second = upload(admin, "准备在发布前取消的第二篇文本。", "cancel.txt").json()["items"][0]
    grant(admin, second["document_id"])

    class CancelAtPublishGate(SourceIndex):
        def publish_operation(self, task, records, scheme):
            decided = admin.post(f"/api/tasks/{task['id']}/cancel", json={"reason": "操作者在发布前取消"})
            assert decided.status_code == 200, decided.text
            assert decided.json()["status"] == "cancelled"
            return super().publish_operation(task, records, scheme)

    assert counting(settings, CancelAtPublishGate).run_once(task_id=second["id"])
    assert operation_of(settings, second["id"]) is None
    view = admin.get(f"/api/tasks/{second['id']}").json()
    assert (view["status"], view["stage"]) == ("cancelled", "cancelled")
    assert admin.get(f"/api/documents/{second['document_id']}").status_code == 404
    assert active_snapshot(settings) == active_before
    # A cancelled task is not resurrected by retry, by a repeated cancel, or by a later worker.
    assert admin.post(f"/api/tasks/{second['id']}/retry", json={}).status_code == 409
    assert admin.post(f"/api/tasks/{second['id']}/cancel", json={}).status_code == 200
    assert counting(settings).run_once(task_id=second["id"]) is False

    # Cancel lands after the publishing intent is durable: the publication wins.
    third = upload(admin, "发布意图已提交的第三篇文本。", "late.txt").json()["items"][0]
    grant(admin, third["document_id"])

    class CancelAfterIntent(SourceIndex):
        def _finish_operation(self, guard, operation):
            decided = admin.post(f"/api/tasks/{third['id']}/cancel", json={"reason": "取消来得太晚"})
            assert decided.status_code == 409, decided.text
            raise RuntimeError("injected_stop_after_publishing_intent")

    interrupted = counting(settings, CancelAfterIntent)
    assert interrupted.run_once(task_id=third["id"])
    assert sent(interrupted) == 1
    operation = operation_of(settings, third["id"])
    assert operation["state"] == "publishing"
    assert admin.get(f"/api/tasks/{third['id']}").json()["status"] == "indexing"
    late = admin.post(f"/api/tasks/{third['id']}/cancel", json={})
    assert late.status_code == 409 and "Traceback" not in late.text
    assert admin.post(f"/api/tasks/{third['id']}/retry", json={}).status_code == 409
    restarted = counting(settings)
    assert restarted.run_once(task_id=third["id"])
    assert sent(restarted) == 0
    assert operation_of(settings, third["id"])["target_snapshot_id"] == operation["target_snapshot_id"]
    assert admin.get(f"/api/tasks/{third['id']}").json()["status"] == "ready"
    assert "发布意图" in admin.get(f"/api/documents/{third['document_id']}").json()["content"]

    # Current capability and task management scope decide, never the submitter identity.
    scope_only, scope_user = member(admin, settings, ["knowledge:acl"])
    assign_manager(admin, settings, third["document_id"], scope_user["id"])
    assert scope_only.post(f"/api/tasks/{third['id']}/cancel", json={}).status_code == 403
    assert scope_only.post(f"/api/tasks/{third['id']}/retry", json={}).status_code == 403
    assert scope_only.post(f"/api/tasks/{third['id']}/adjudicate", json={"state": "failed", "reason": "越权"}).status_code == 403
    # A governor who cannot read the body still gets the safe id/status but no filename.
    assert scope_only.get(f"/api/tasks/{third['id']}").json()["filename"] is None
    scope_only.close()

    capability, capability_user = member(admin, settings, ["knowledge:import"])
    # The capability alone does not grant visibility: missing and denied share one code.
    assert capability.post(f"/api/tasks/{third['id']}/cancel", json={}).status_code == 404
    assert capability.get(f"/api/tasks/{third['id']}").status_code == 404
    capability.close()

    governor, governor_user = member(admin, settings, ["knowledge:import", "knowledge:acl"])
    assign_manager(admin, settings, third["document_id"], governor_user["id"])
    revoked = governor.post(f"/api/tasks/{third['id']}/cancel", json={"reason": "已完成不可取消"})
    assert revoked.status_code == 409 and "Traceback" not in revoked.text
    # A task with a live lease refuses a racing duplicate retry with the same CAS.
    live = upload(admin, "租约仍在时重试被拒绝。", "live.txt").json()["items"][0]
    grant(admin, live["document_id"])
    assign_manager(admin, settings, live["document_id"], governor_user["id"])
    claimed = ImportWorker(settings).claim(live["id"])
    assert claimed["status"] == "parsing"
    assert governor.post(f"/api/tasks/{live['id']}/retry", json={}).status_code == 409
    cancelled = governor.post(f"/api/tasks/{live['id']}/cancel", json={"reason": "取消进行中的任务"})
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    with connect(settings) as db:
        row = db.execute("SELECT * FROM knowledge_import_tasks WHERE id=%s", (live["id"],)).fetchone()
    assert row["lease_token"] is None and row["cancel_requested"] is True
    governor.close()
