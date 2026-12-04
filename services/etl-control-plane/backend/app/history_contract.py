"""Immutable interfaces shared by the isolated historical data-plane worker.

Descriptors carry no credentials or business rows. Only history_runtime constructs
these from original signed facts; the stream receives already authorized adapters.
"""
from dataclasses import dataclass
from decimal import Decimal
import math
from typing import Callable, ContextManager, Iterator, Literal, Protocol


@dataclass(frozen=True)
class HistoryColumn:
    name: str
    kind: Literal['integer', 'text', 'decimal', 'float']
    nullable: bool


@dataclass(frozen=True)
class HistoryStreamDescriptor:
    build_id: str
    load_handle: str
    database: str
    stable_table: str
    delta_table: str
    columns: tuple[HistoryColumn, ...]
    primary_key: str
    updated_at: str
    select_sql: str
    max_batch_rows: int = 128
    max_batch_bytes: int = 1048576


@dataclass(frozen=True)
class HistoryStreamResult:
    rows: int
    batches: int
    content_sha256: str
    source_eof: bool


def normalize_history_value(column: HistoryColumn, value):
    """Return the one JSON-safe representation used by stream and digest paths."""
    if value is None:
        if column.nullable:
            return None
        raise TypeError("null_not_allowed")
    if column.kind == "integer":
        if type(value) is not int or not -(2 ** 63) <= value < 2 ** 63:
            raise TypeError("integer_required")
        return value
    if column.kind == "text":
        if type(value) is not str:
            raise TypeError("text_required")
        return value
    if column.kind == "decimal":
        if not isinstance(value, Decimal) or not value.is_finite():
            raise TypeError("decimal_required")
        return str(value)
    if column.kind == "float":
        if type(value) is not float or not math.isfinite(value):
            raise TypeError("float_required")
        return value
    raise TypeError("history_type_unknown")


class HistorySource(Protocol):
    def open(self, descriptor: HistoryStreamDescriptor) -> ContextManager[Iterator[dict]]:
        """One bounded-buffer read. Adapter reauthorizes before opening the cursor.

        Rows must be returned in strictly increasing integer PK order. The source
        may not materialize the entire result. No reconnect or automatic retry.
        """
        ...


class HistorySink(Protocol):
    def send(self, handle: str, batch, body: bytes) -> dict:
        """ManagedLoad.send: durable single dispatch, original receipt only."""
        ...


@dataclass(frozen=True)
class HistorySupervisionInput:
    load_handle: str
    binding_sha256: str
    baseline: dict
    budget: dict
    accepted_at: str
    worker_finished: bool = False
    previous: dict | None = None
    stop_id: str | None = None
    authorization_valid: bool = True


# Stream entrypoint: history_stream.run_stream(descriptor, *, source, sink,
# before_batch: Callable[[], None]) -> HistoryStreamResult.
# before_batch MUST raise when authorization/stop/supervision is invalid; stream
# calls it before the read, every bounded read and before every sink submission.
# Each body is UTF-8 JSONL with exact descriptor field names and canonical values;
# content_sha256 = SHA256(concatenated canonical UTF-8 JSON arrays + b'\n'), using
# descriptor column order, ensure_ascii=False, separators=(',', ':'), allow_nan=False.
# Unknown/failed receipt raises a controlled ValueError and never resubmits.
# No source/sink dependencies, sessions or credentials are constructed internally.
#
# Supervisor entrypoint: history_supervision.observe_history(input, *, sessions)
# -> dict with {phase, reasons, sample, metrics, load_quiescent, admission_closed,
#              history_rows, history_bytes, byte_kind, observed_at, counter_epoch}.
# It independently reads/locks original LoadRun/LoadBatch journals. A dispatching
# batch at the formal 2s observation barrier immediately closes admission and
# vetoes publication, as ADR0004 requires; there is NO startup/inflight grace.
# Unknown / failed / revoked / stop also closes. Successful complete observation
# refreshes last_observed_at, and staleness >6s closes, never reopens. before_batch
# only validates the latest send-window/authority, never performs an observation.
# baseline is the immutable final delta sample, source/evaluated/valid/rejected
# unchanged; sink_bytes/final_output add ONLY successful original history receipt
# LoadBytes/NumberLoadedRows; elapsed includes all time since parent accepted_at.
# Receipts being dispatched never invent bytes. Finished requires worker EOF plus
# closed admission, quiescence, all original successful receipts and original budget.
