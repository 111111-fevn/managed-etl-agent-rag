"""Public history supervision seam with real PG; injected transport is L1, not L2."""
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json

from app.history_contract import HistorySupervisionInput
from app.history_supervision import observe_history
from sqlalchemy import select
from app.managed_load import BatchKey, LoadBatch, LoadRun, ManagedLoad, TransportReceipt
from verify_managed_load_fixtures import binding, journal_database


class OriginalReceipt:
    def send(self, frozen, label, body):
        raw = json.dumps({"Label": label, "TxnId": 51, "Status": "Success",
            "LoadBytes": 115, "TwoPhaseCommit": "false", "NumberTotalRows": 5,
            "NumberLoadedRows": 5, "NumberFilteredRows": 0, "NumberUnselectedRows": 0}).encode()
        return TransportReceipt(raw, frozen.physical_cluster_id, frozen.database, frozen.table,
                                frozen.object_id, frozen.backend_ids[0])


def request_for(frozen):
    now = datetime.now(timezone.utc)
    baseline = {"contract_version": "runtime-supervision-v1", "source": "delta-original",
        "counter_epoch": "delta-epoch", "observed_at": now.isoformat(), "state": "finished",
        "byte_kind": "measured", "source_read": 10, "evaluated": 10, "valid": 10,
        "rejected": 0, "final_output": 10, "sink_bytes": 100, "elapsed_seconds": 1.0}
    digest = hashlib.sha256(json.dumps(asdict(frozen), sort_keys=True,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return HistorySupervisionInput(frozen.command_id, digest, baseline,
        {"max_rows": 100000, "max_bytes": 268435456, "max_seconds": 600,
         "max_amplification": 2, "max_reject_ratio": .2},
        (now - timedelta(seconds=1)).isoformat(), worker_finished=True)


def safety_cases(sessions):
    cases = []
    for name in ("revoked", "stop", "binding", "stale", "missing_rows", "unknown", "reset"):
        frozen = binding()
        load = ManagedLoad(OriginalReceipt(), sessions)
        load.bind(frozen)
        load.send(frozen.command_id, BatchKey(0, 0), b"row")
        request = replace(request_for(frozen), worker_finished=False)
        if name == "revoked":
            request = replace(request, authorization_valid=False)
        elif name == "stop":
            request = replace(request, stop_id="operator-stop")
        elif name == "binding":
            request = replace(request, binding_sha256="0" * 64)
        elif name in ("stale", "missing_rows", "unknown"):
            with sessions.begin() as db:
                if name == "stale":
                    db.get(LoadRun, frozen.command_id).last_observed_at -= timedelta(seconds=7)
                else:
                    batch = db.scalar(select(LoadBatch).where(LoadBatch.command_id == frozen.command_id))
                    if name == "unknown":
                        batch.phase, batch.receipt = "unknown", None
                    else:
                        batch.receipt = {k: v for k, v in batch.receipt.items() if k != "NumberLoadedRows"}
        elif name == "reset":
            good = observe_history(request, sessions=sessions)
            previous = {**good["sample"], "sink_bytes": 216}
            request = replace(request, previous=previous)
        observed = observe_history(request, sessions=sessions)
        assert observed["phase"] == "unsafe" and observed["admission_closed"], (name, observed)
        repeated = observe_history(request_for(frozen), sessions=sessions)
        assert repeated["phase"] == "unsafe", (name, repeated)
        if name in ("unknown", "missing_rows"):
            assert observed["history_bytes"] is None and not observed["load_quiescent"], observed
        cases.append(name)
    # The transport callback executes after the durable dispatch intent. A
    # formal observation must close immediately, even well below six seconds.
    frozen = binding()
    request = replace(request_for(frozen), worker_finished=False)
    class DuringDispatch(OriginalReceipt):
        def send(self, *args):
            observed = observe_history(request, sessions=sessions)
            assert observed["phase"] == "unsafe" and observed["history_bytes"] is None, observed
            assert observed["admission_closed"] and not observed["load_quiescent"], observed
            return super().send(*args)
    load = ManagedLoad(DuringDispatch(), sessions)
    load.bind(frozen)
    load.send(frozen.command_id, BatchKey(0, 0), b"row")
    after = observe_history(request_for(frozen), sessions=sessions)
    assert after["phase"] == "unsafe" and after["load_quiescent"], after
    cases.append("dispatch_closes_immediately_and_late_success_cannot_clear")
    return cases


def main():
    with journal_database() as sessions:
        frozen = binding()
        load = ManagedLoad(OriginalReceipt(), sessions)
        handle = load.bind(frozen)
        load.send(handle, BatchKey(0, 0), b"five fixture rows")
        load.close(handle, "history-eof")
        result = observe_history(request_for(frozen), sessions=sessions)
        assert result["phase"] == "finished", result
        assert result["history_rows"] == 5 and result["history_bytes"] == 115, result
        assert result["metrics"]["source_read"] == 10, result
        assert result["metrics"]["final_output"] == 15, result
        assert result["metrics"]["sink_bytes"] == 215, result
        assert result["metrics"]["amplification"] == 1.5, result
        assert result["load_quiescent"] and result["admission_closed"], result
        # A budget veto after EOF must latch even if a later caller supplies
        # a larger budget. EOF is not a way to clear a persisted safety veto.
        limited = replace(request_for(frozen), budget={**request_for(frozen).budget, "max_bytes": 200})
        veto = observe_history(limited, sessions=sessions)
        assert "bytes_exceeded" in veto["reasons"], veto
        later = observe_history(request_for(frozen), sessions=sessions)
        assert later["phase"] == "unsafe", later
        print(json.dumps({"history_original_receipts": "passed", "safety_cases": safety_cases(sessions),
                          "real_l2_qualified": False}))


if __name__ == "__main__":
    main()
