"""Bounded historical data movement through authorized source and load seams.

Run inside the isolated data-plane process. This module constructs no SQL,
credentials, connections, or publication facts. Receipts stay in ManagedLoad
journals; the returned digest describes the stream sent, not independent proof.
"""
import hashlib
import json
from typing import Callable

from .history_contract import (HistoryColumn, HistorySource, HistorySink, HistoryStreamDescriptor,
                                HistoryStreamResult, normalize_history_value)
from .managed_load import BatchKey


class _StreamFailure(ValueError):
    """Controlled reason only: never carry credentials or business rows."""


class _SourceContext:
    def __init__(self, source, descriptor):
        self.source, self.descriptor = source, descriptor

    def __enter__(self):
        try:
            self.manager = self.source.open(self.descriptor)
            return self.manager.__enter__()
        except Exception:
            raise _StreamFailure("history_source_failed") from None

    def __exit__(self, exc_type, exc, tb):
        try:
            suppressed = self.manager.__exit__(exc_type, exc, tb)
        except Exception:
            if exc_type is not None:
                return False
            raise _StreamFailure("history_source_failed") from None
        if exc_type is not None:
            return False
        return suppressed


def _open(source, descriptor):
    return _SourceContext(source, descriptor)


def _guard(before_batch):
    try:
        before_batch()
    except Exception:
        raise _StreamFailure("history_guard_failed") from None


def _send(sink, handle, sequence, body, rows):
    try:
        outcome = sink.send(handle, BatchKey(0, sequence), body)
    except Exception:
        raise _StreamFailure("history_sink_failed") from None
    receipt = outcome.get("receipt") if isinstance(outcome, dict) else None
    counters = {"NumberTotalRows": rows, "NumberLoadedRows": rows,
                "NumberFilteredRows": 0, "NumberUnselectedRows": 0}
    if (not isinstance(receipt, dict) or outcome.get("phase") != "receipt"
            or outcome.get("reason") is not None
            or not isinstance(outcome.get("label"), str) or not outcome["label"]
            or receipt.get("Label") != outcome["label"] or receipt.get("Status") != "Success"
            or any(type(receipt.get(key)) is not int or receipt[key] != value
                   for key, value in counters.items())
            or type(receipt.get("LoadBytes")) is not int or not 0 < receipt["LoadBytes"] < 2 ** 63):
        raise _StreamFailure("history_receipt_invalid")


def _validate(descriptor):
    if (not isinstance(descriptor, HistoryStreamDescriptor)
            or type(descriptor.max_batch_rows) is not int
            or not 1 <= descriptor.max_batch_rows <= 128
            or type(descriptor.max_batch_bytes) is not int
            or not 1 <= descriptor.max_batch_bytes <= 1048576
            or type(descriptor.columns) is not tuple or not descriptor.columns
            or any(not isinstance(c, HistoryColumn) or type(c.name) is not str or not c.name
                   or c.kind not in ("integer", "text", "decimal", "float") or type(c.nullable) is not bool
                   for c in descriptor.columns)
            or any(type(value) is not str or not value for value in (
                descriptor.build_id, descriptor.load_handle, descriptor.database,
                descriptor.stable_table, descriptor.delta_table, descriptor.primary_key,
                descriptor.updated_at, descriptor.select_sql))):
        raise _StreamFailure("history_descriptor_invalid")
    names = [c.name for c in descriptor.columns]
    if (len(set(names)) != len(names) or descriptor.primary_key not in names
            or descriptor.updated_at not in names):
        raise _StreamFailure("history_descriptor_invalid")
    pk = descriptor.columns[names.index(descriptor.primary_key)]
    if pk.kind != "integer" or pk.nullable:
        raise _StreamFailure("history_descriptor_invalid")


def run_stream(descriptor: HistoryStreamDescriptor, *, source: HistorySource,
               sink: HistorySink, before_batch: Callable[[], None]) -> HistoryStreamResult:
    _validate(descriptor)
    digest = hashlib.sha256()
    rows = batches = batch_rows = 0
    body = bytearray()
    names = tuple(column.name for column in descriptor.columns)
    last_pk = None
    _guard(before_batch)
    with _open(source, descriptor) as stream:
        while True:
            _guard(before_batch)
            try:
                row = next(stream)
            except StopIteration:
                break
            except Exception:
                raise _StreamFailure("history_source_failed") from None
            if not isinstance(row, dict) or set(row) != set(names):
                raise _StreamFailure("history_row_invalid")
            values = [row[name] for name in names]
            try:
                normalized = [normalize_history_value(column, value) for column, value in zip(descriptor.columns, values)]
            except (TypeError, ValueError, OverflowError):
                raise _StreamFailure("history_row_invalid") from None
            pk = row[descriptor.primary_key]
            if last_pk is not None and pk <= last_pk:
                raise _StreamFailure("history_pk_order_invalid")
            last_pk = pk
            try:
                canonical = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"),
                                      allow_nan=False) + "\n"
                line = (json.dumps(dict(zip(names, normalized)),
                                   ensure_ascii=False, separators=(",", ":"),
                                   allow_nan=False) + "\n").encode("utf-8")
            except UnicodeEncodeError:
                raise _StreamFailure("history_row_invalid") from None
            except (TypeError, ValueError, OverflowError):
                raise _StreamFailure("history_row_too_large") from None
            digest.update(canonical.encode("utf-8"))
            if len(line) > descriptor.max_batch_bytes:
                raise _StreamFailure("history_row_too_large")
            if len(body) + len(line) > descriptor.max_batch_bytes:
                _guard(before_batch)
                _send(sink, descriptor.load_handle, batches, bytes(body), batch_rows)
                batches += 1
                body.clear()
                batch_rows = 0
            body.extend(line)
            rows += 1
            batch_rows += 1
            if batch_rows == descriptor.max_batch_rows:
                _guard(before_batch)
                _send(sink, descriptor.load_handle, batches, bytes(body), batch_rows)
                batches += 1
                body.clear()
                batch_rows = 0
        if body:
            _guard(before_batch)
            _send(sink, descriptor.load_handle, batches, bytes(body), batch_rows)
            batches += 1
    _guard(before_batch)
    return HistoryStreamResult(rows, batches, digest.hexdigest(), True)
