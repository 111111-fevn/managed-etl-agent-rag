"""Original historical load receipts under the unchanged two-second barrier.

The caller owns scheduling and persists the returned observation. This module
closes admission durably; it cannot fence an already dispatched network request.
"""
from datetime import datetime
import hashlib
import json

from sqlalchemy import func, select

from .history_contract import HistorySupervisionInput
from .managed_load import LoadBatch, LoadRun
from .runtime_supervision import evaluate_observation, supervision_contract


def _receipt_counts(batch):
    receipt = batch.receipt
    if batch.phase != "receipt" or not isinstance(receipt, dict):
        raise ValueError("history_receipt_incomplete")
    if receipt.get("Status") != "Success" or receipt.get("Label") != batch.label:
        raise ValueError("history_receipt_unsuccessful")
    keys = ("LoadBytes", "NumberTotalRows", "NumberLoadedRows",
            "NumberFilteredRows", "NumberUnselectedRows", "TxnId")
    if any(type(receipt.get(key)) is not int or not 0 <= receipt[key] < 2 ** 63 for key in keys):
        raise ValueError("history_receipt_counters_invalid")
    if (receipt["TxnId"] == 0 or receipt.get("TwoPhaseCommit") != "false"
            or receipt["NumberFilteredRows"] or receipt["NumberUnselectedRows"]
            or receipt["NumberTotalRows"] != receipt["NumberLoadedRows"]):
        raise ValueError("history_receipt_rows_inconsistent")
    return receipt["NumberLoadedRows"], receipt["LoadBytes"]


def _aggregate(request, run, history_rows, history_bytes, now):
    base = request.baseline
    contract = supervision_contract(request.budget)
    # This is an immutable, already-finalized delta sample, not a refreshed live
    # source observation. Validate its internal semantics at its original time.
    original_time = datetime.fromisoformat(base["observed_at"])
    assessment = evaluate_observation(contract, base, None, original_time)
    if assessment["status"] != "finished":
        raise ValueError("history_delta_baseline_invalid")
    accepted = datetime.fromisoformat(request.accepted_at)
    elapsed = (now - accepted).total_seconds()
    if elapsed < 0:
        raise ValueError("history_acceptance_time_invalid")
    epoch = hashlib.sha256((base["counter_epoch"] + ":" + run.counter_epoch).encode()).hexdigest()
    sample = {**base, "source": "history_original_journal_v1:" + base["source"],
              "counter_epoch": epoch, "observed_at": now.isoformat(),
              "state": "finished" if request.worker_finished else "running",
              "final_output": base["final_output"] + history_rows,
              "sink_bytes": base["sink_bytes"] + history_bytes,
              "elapsed_seconds": max(base["elapsed_seconds"], elapsed)}
    return sample, evaluate_observation(contract, sample, request.previous, now)


def observe_history(request: HistorySupervisionInput, *, sessions):
    """Read original journals atomically; any uncertainty permanently closes admission."""
    with sessions.begin() as db:
        run = db.scalar(select(LoadRun).where(LoadRun.command_id == request.load_handle).with_for_update())
        if run is None:
            raise ValueError("history_load_run_missing")
        now = db.scalar(select(func.clock_timestamp()))
        batches = list(db.scalars(select(LoadBatch).where(LoadBatch.command_id == request.load_handle)))
        reasons = []
        digest = hashlib.sha256(json.dumps(run.binding, sort_keys=True, separators=(",", ":"),
                                           allow_nan=False).encode()).hexdigest()
        if request.binding_sha256 != run.binding_sha256 or digest != run.binding_sha256:
            reasons.append("history_binding_mismatch")
        age = (now - run.last_observed_at).total_seconds()
        if age < 0 or age > 6:
            reasons.append("history_supervision_stale")
        if not request.authorization_valid:
            reasons.append("history_authorization_revoked")
        if request.stop_id:
            reasons.append("history_stop_requested")
        if run.closed and run.close_id != "history-eof":
            reasons.append("history_admission_previously_closed")
        if run.closed and run.close_id == "history-eof" and not request.worker_finished:
            reasons.append("history_eof_not_confirmed")
        history_rows = history_bytes = 0
        receipts_complete = True
        for batch in batches:
            try:
                rows, byte_count = _receipt_counts(batch)
                history_rows += rows
                history_bytes += byte_count
            except ValueError as error:
                receipts_complete = False
                reasons.append(str(error))
        sample = None
        assessment = {"metrics": {}}
        if receipts_complete and not reasons:
            try:
                sample, assessment = _aggregate(request, run, history_rows, history_bytes, now)
                reasons.extend(assessment["reasons"])
            except (KeyError, ValueError, TypeError, OverflowError):
                reasons.append("history_observation_invalid")
        if reasons:
            run.closed = True
            if run.close_id is None or run.close_id == "history-eof":
                run.close_id = request.stop_id or "history-supervision-veto"
        elif request.worker_finished:
            run.closed = True
            if run.close_id is None:
                run.close_id = "history-eof"
        # Only a complete trusted observation renews the send window. Never
        # refresh time on an incomplete journal or on an unauthorized read.
        if not reasons:
            run.last_observed_at = now
        return {"phase": "unsafe" if reasons else "finished" if request.worker_finished else "observing",
                "reasons": sorted(set(reasons)), "sample": sample,
                "metrics": assessment["metrics"],
                "load_quiescent": run.closed and receipts_complete,
                "admission_closed": run.closed, "history_rows": history_rows if receipts_complete else None,
                "history_bytes": history_bytes if receipts_complete else None,
                "byte_kind": "measured" if receipts_complete else "unavailable",
                "observed_at": now.isoformat(), "counter_epoch": sample["counter_epoch"] if sample else None}
