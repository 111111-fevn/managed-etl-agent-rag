"""Public historical worker lifecycle against random real PostgreSQL, not L2.

The first vertical slice proves absent independent deployment cannot create a
history object, dispatch a load or move a watermark. Originals are from the real
public execution fixture; only external metadata/network are fixture adapters.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
from time import monotonic
from dataclasses import asdict
from unittest.mock import patch

from app.evidence import lock_tenant
from app.history_runtime import observe_build
from app.managed_load import BatchKey, LoadRun, ManagedLoad
from test_history_supervision import OriginalReceipt, request_for
from verify_managed_load_fixtures import binding
from app import main  # Register additive tables before random schema creation.
from app.history_runtime import prepare_history
from app.incremental_history import HistoryBuild
from verify_real_runtime_fixtures import database


def concurrent_formal_barrier(sessions):
    frozen, entered, release = binding(), Event(), Event()
    request = request_for(frozen)
    class LockedSend(OriginalReceipt):
        def send(self, *args):
            with sessions.begin() as db:
                lock_tenant(db, 'history-concurrent-fixture')
                entered.set()
                assert release.wait(5), 'sender fixture was not released'
                return super().send(*args)
    class Authority:
        def current(self, db, command_id, **kwargs):
            # If the observer incorrectly authorizes before its formal barrier,
            # this waits for the sender and the two-second assertion fails.
            lock_tenant(db, 'history-concurrent-fixture')
    with sessions.begin() as db:
        db.add(HistoryBuild(command_id=frozen.command_id, run_id=frozen.run_id, phase='running',
            inputs={'load_handle': frozen.command_id, 'baseline': request.baseline,
                'budget': request.budget, 'accepted_at': request.accepted_at},
            result={}, reason=None, updated_at=datetime.now(timezone.utc)))
    load = ManagedLoad(LockedSend(), sessions)
    load.bind(frozen)
    with ThreadPoolExecutor(max_workers=1) as executor:
        sent = executor.submit(load.send, frozen.command_id, BatchKey(0, 0), b'fixture')
        assert entered.wait(2), 'sender did not reserve dispatch'
        try:
            started = monotonic()
            observed = observe_build(frozen.command_id, sessions=sessions, authority=Authority())
            elapsed = monotonic() - started
            assert elapsed < 2 and observed['phase'] == 'unsafe', (elapsed, observed)
            with sessions() as db:
                assert db.get(LoadRun, frozen.command_id).closed
                assert db.get(HistoryBuild, frozen.command_id).phase == 'unknown'
        finally:
            release.set()
        assert sent.result(timeout=2)['phase'] == 'receipt'
    repeated = observe_build(frozen.command_id, sessions=sessions, authority=Authority())
    assert repeated['phase'] == 'unknown' and not repeated['result']['publication_eligible'], repeated
    return elapsed


def late_completion_cannot_clear_veto(sessions):
    """Public deliveries after a formal veto are idempotent and cannot reopen work."""
    from app.history_runtime import run_history
    frozen = binding()
    with sessions.begin() as db:
        db.add(HistoryBuild(command_id=frozen.command_id, run_id=frozen.run_id, phase='unknown',
            inputs={'load_handle': frozen.command_id}, result={'publication_eligible': False},
            reason='history-supervision-veto', updated_at=datetime.now(timezone.utc)))
    # Both worker deliveries use the public entry point. The first late receipt and
    # the second redelivery observe the durable veto; neither can call private finish.
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    start = Barrier(2)
    def deliver():
        start.wait(timeout=2)
        return run_history(frozen.command_id, sessions=sessions)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(deliver), pool.submit(deliver)
        assert first.result(timeout=5) == 'unknown'
        assert second.result(timeout=5) == 'unknown'
    with sessions() as db:
        row = db.get(HistoryBuild, frozen.command_id)
        assert row.phase == 'unknown' and row.reason == 'history-supervision-veto'
        assert row.result['publication_eligible'] is False


def inflight_completion_cannot_clear_formal_veto(sessions):
    """An already-running completion must reload the concurrent permanent veto."""
    from app.history_runtime import _finish_history
    frozen = binding()
    request = request_for(frozen)
    load = ManagedLoad(OriginalReceipt(), sessions)
    load.bind(frozen)
    load.send(frozen.command_id, BatchKey(0, 0), b'fixture-history-rows')
    load.close(frozen.command_id, 'history-eof')
    with sessions.begin() as db:
        db.add(HistoryBuild(command_id=frozen.command_id, run_id=frozen.run_id, phase='verifying',
            inputs={'load_handle': frozen.command_id, 'baseline': request.baseline,
                'budget': request.budget, 'accepted_at': request.accepted_at},
            result={'stream': {'source_eof': True}, 'publication_eligible': False,
                'observation': {'phase': 'finished', 'reasons': [], 'byte_kind': 'measured'}},
            reason=None, updated_at=datetime.now(timezone.utc)))
    entered, release = Event(), Event()
    class RevokedAuthority:
        def current(self, *args, **kwargs):
            raise ValueError('fixture history authority revoked during content verification')
    def completing():
        try:
            with sessions.begin() as db:
                # Keep a stale ORM object, as a worker can during content verification.
                stale = db.get(HistoryBuild, frozen.command_id)
                assert stale.phase == 'verifying'
                entered.set()
                assert release.wait(5), 'completion fixture was not released'
                _finish_history(db, frozen.command_id, {'fixture': 'late verification result'})
        except ValueError as error:
            assert str(error) == 'history_verification_changed'
            return 'veto_retained'
        raise AssertionError('late completion incorrectly granted publication eligibility')
    with ThreadPoolExecutor(max_workers=1) as pool:
        completion = pool.submit(completing)
        assert entered.wait(2), 'completion fixture never loaded its original state'
        try:
            observation = observe_build(frozen.command_id, sessions=sessions, authority=RevokedAuthority())
            assert observation['phase'] == 'unsafe'
            with sessions() as db:
                assert db.get(LoadRun, frozen.command_id).close_id == 'history-supervision-veto'
                assert db.get(HistoryBuild, frozen.command_id).phase == 'unknown'
        finally:
            release.set()
        assert completion.result(timeout=5) == 'veto_retained'
    with sessions() as db:
        row = db.get(HistoryBuild, frozen.command_id)
        assert row.phase == 'unknown' and row.reason == 'history_supervision_veto'
        assert row.result['publication_eligible'] is False
        assert db.get(LoadRun, frozen.command_id).close_id == 'history-supervision-veto'


def prepared_delivery_is_single_owner(sessions, signer):
    """Two public deliveries cannot dispatch CREATE twice; late failure stays vetoed."""
    from types import SimpleNamespace
    from app.execution import ExecutionRun, ManagedCommand
    from app.history_runtime import run_history
    from verify_real_runtime_fixtures import seed
    command_id, _, _, _ = seed(sessions, signer, b'fixture-network-receipt')
    entered, release = Event(), Event()
    calls = []
    with sessions.begin() as db:
        command = db.get(ManagedCommand, command_id)
        run = db.get(ExecutionRun, command.run_id)
        db.add(HistoryBuild(command_id=command_id, run_id=run.id, phase='prepared',
            inputs={'specification': {'target_table': 'approved_table', 'object_run_id': run.id + '-history',
                'schema': []}, 'load_handle': 'history-' + command_id},
            result={'publication_eligible': False}, reason=None, updated_at=datetime.now(timezone.utc)))
    class Objects:
        def create_shadow(self, *args):
            calls.append(args)
            entered.set()
            assert release.wait(5), 'CREATE fixture was not released'
            raise OSError('fixture CREATE acknowledgement lost')
    class Authority:
        history_deployment = {'format': 'history-worker-deployment/v1'}
        objects_factory = lambda self, *args: Objects()
        def current(self, db, cid, **kwargs):
            command = db.get(ManagedCommand, cid)
            lock_tenant(db, command.tenant_id)
            row = db.get(HistoryBuild, cid)
            if row.reason or row.result.get('control_fence'):
                raise ValueError('history_build_veto')
            return row, db.get(ExecutionRun, command.run_id), {}, 'fixture-only', SimpleNamespace(), {
                'sql_route': {'host': '192.0.2.1'}}
    authority = Authority()
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(run_history, command_id, sessions=sessions, authority=authority)
        assert entered.wait(2), 'first public delivery never reached CREATE'
        try:
            assert run_history(command_id, sessions=sessions, authority=authority) == 'creating'
            with sessions() as db:
                row = db.get(HistoryBuild, command_id)
                assert row.result['creation_dispatch_started'] is True
                assert not row.result.get('creation_call_settled')
        finally:
            release.set()
        assert first.result(timeout=5) == 'history_unknown'
    assert len(calls) == 1
    assert run_history(command_id, sessions=sessions, authority=authority) == 'unknown'
    with sessions() as db:
        row = db.get(HistoryBuild, command_id)
        assert row.phase == 'unknown' and not row.result['publication_eligible']
        assert row.result['creation_dispatch_started'] and not row.result.get('creation_call_settled')


def run():
    with database() as (sessions, signer):
        # A fabricated command must never be accepted even with an injected
        # deployment; the public worker seam resolves its original signed parent.
        try:
            prepare_history('missing-command', sessions=sessions, manifest={})
            raise AssertionError('history accepted missing original command')
        except ValueError as error:
            assert str(error) == 'real_command_missing'
        with sessions() as db:
            assert db.get(HistoryBuild, 'missing-command') is None
        elapsed = concurrent_formal_barrier(sessions)
        assert elapsed < 2
        late_completion_cannot_clear_veto(sessions)
        inflight_completion_cannot_clear_formal_veto(sessions)
        prepared_delivery_is_single_owner(sessions, signer)
    print('history runtime missing original command rejected; real PG protocol, not L2')


if __name__ == '__main__':
    run()
