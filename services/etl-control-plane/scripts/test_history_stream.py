"""L0 public-seam behavior tests only; no real Doris, journal, or L2 claim.

Run with backend on PYTHONPATH and application dependencies installed. The inert
PostgreSQL URL is required by ManagedLoad imports; these tests never connect.
"""
from contextlib import contextmanager
from dataclasses import asdict, replace
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.history_contract import HistoryColumn, HistoryStreamDescriptor
from app.history_runtime import _content_digest, _history_column_kind
from app.history_stream import run_stream


def descriptor(**changes):
    frozen = HistoryStreamDescriptor(
        "build-fixture", "load-fixture", "fixture_db", "stable", "delta",
        (HistoryColumn("id", "integer", False), HistoryColumn("name", "text", True),
         HistoryColumn("updated_at", "integer", False)),
        "id", "updated_at", "SELECT frozen_merge_columns FROM frozen_merge ORDER BY id")
    return replace(frozen, **changes)


class MemorySource:
    def __init__(self, rows):
        self.rows = rows
        self.opened = self.closed = False
        self.descriptor = None
        self.consumed = 0

    @contextmanager
    def open(self, frozen):
        self.opened, self.descriptor = True, frozen
        def stream():
            for row in self.rows:
                self.consumed += 1
                yield row
        try:
            yield stream()
        finally:
            self.closed = True


class MemorySink:
    def __init__(self):
        self.submissions = []

    def send(self, handle, batch, body):
        self.submissions.append((handle, batch, body))
        count = len(body.splitlines())
        return {"label": "fixture-label", "phase": "receipt", "reason": None,
                "receipt": {"Label": "fixture-label", "Status": "Success",
                            "NumberTotalRows": count, "NumberLoadedRows": count,
                            "NumberFilteredRows": 0, "NumberUnselectedRows": 0,
                            "LoadBytes": 115}}


class HistoryStreamTest(unittest.TestCase):
    def test_empty_exact_limit_and_serialization_failure_are_not_silently_dropped(self):
        source, sink = MemorySource([]), MemorySink()
        result = run_stream(descriptor(), source=source, sink=sink, before_batch=lambda: None)
        self.assertEqual(asdict(result), {"rows": 0, "batches": 0, "source_eof": True,
            "content_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"})
        self.assertEqual(sink.submissions, [])
        row = {"id": 1, "name": "n", "updated_at": 1}
        result = run_stream(descriptor(max_batch_bytes=35), source=MemorySource([row]),
                            sink=MemorySink(), before_batch=lambda: None)
        self.assertEqual(result.rows, 1)
        for broken, reason in (({**row, "name": "\ud800"}, "history_row_invalid"),
                               ({**row, "id": 10 ** 5000}, "history_row_invalid")):
            with self.subTest(reason=reason):
                source, sink = MemorySource([broken]), MemorySink()
                with self.assertRaisesRegex(ValueError, "^" + reason + "$"):
                    run_stream(descriptor(), source=source, sink=sink, before_batch=lambda: None)
                self.assertTrue(source.closed)
                self.assertEqual(sink.submissions, [])

    def test_invalid_descriptor_cannot_open_source_or_exceed_hard_limits(self):
        cases = [{"max_batch_rows": 129}, {"max_batch_rows": 0}, {"max_batch_rows": True},
                 {"max_batch_bytes": 1048577}, {"max_batch_bytes": 0},
                 {"max_batch_bytes": True}, {"primary_key": "missing"},
                 {"columns": ()}, {"columns": (HistoryColumn("id", "float", False),)},
                 {"columns": (HistoryColumn("id", "integer", False),) * 2},
                 {"columns": (HistoryColumn("id", "integer", True),)},
                 {"columns": [HistoryColumn("id", "integer", False)]},
                 {"select_sql": ""}, {"load_handle": ""}]
        for change in cases:
            with self.subTest(change=change):
                source = MemorySource([])
                with self.assertRaisesRegex(ValueError, "^history_descriptor_invalid$"):
                    run_stream(descriptor(**change), source=source, sink=MemorySink(),
                               before_batch=lambda: None)
                self.assertFalse(source.opened)

    def test_source_open_read_close_and_transport_errors_fail_without_leaking_details(self):
        for stage in ("open", "read", "close", "send"):
            with self.subTest(stage=stage):
                source = MemorySource([{"id": 1, "name": "n", "updated_at": 1}])
                sink = MemorySink()
                if stage == "read":
                    def broken_rows():
                        yield {"id": 1, "name": "n", "updated_at": 1}
                        raise OSError("business-row secret")
                    source.rows = broken_rows()
                elif stage in ("open", "close"):
                    open_source = source.open
                    @contextmanager
                    def broken_context(frozen):
                        if stage == "open":
                            raise OSError("source credential secret")
                        with open_source(frozen) as stream:
                            yield stream
                        raise OSError("close secret")
                    source.open = broken_context
                else:
                    def broken_send(handle, key, body):
                        sink.submissions.append((handle, key, body))
                        raise OSError("transport secret")
                    sink.send = broken_send
                reason = "history_sink_failed" if stage == "send" else "history_source_failed"
                with self.assertRaisesRegex(ValueError, "^" + reason + "$"):
                    run_stream(descriptor(), source=source, sink=sink, before_batch=lambda: None)
                if stage != "open":
                    self.assertTrue(source.closed)
                if stage == "read":
                    self.assertEqual(sink.submissions, [])
                if stage == "send":
                    self.assertEqual(len(sink.submissions), 1)

    def test_guard_revocation_cannot_read_or_send_or_report_eof(self):
        for stage in ("open", "read", "send", "finish"):
            with self.subTest(stage=stage):
                source = MemorySource([{"id": 1, "name": "n", "updated_at": 1}])
                sink = MemorySink()
                allowed = True
                if stage == "open":
                    allowed = False
                elif stage == "read":
                    open_source = source.open
                    @contextmanager
                    def revoke_at_open(frozen):
                        nonlocal allowed
                        with open_source(frozen) as stream:
                            allowed = False
                            yield stream
                    source.open = revoke_at_open
                elif stage == "send":
                    def revoke_during_read():
                        nonlocal allowed
                        allowed = False
                        yield {"id": 1, "name": "n", "updated_at": 1}
                    source.rows = revoke_during_read()
                else:
                    send = sink.send
                    def revoke_after_send(handle, key, body):
                        nonlocal allowed
                        result = send(handle, key, body)
                        allowed = False
                        return result
                    sink.send = revoke_after_send
                def guard():
                    if not allowed:
                        raise RuntimeError("secret guard detail")
                with self.assertRaisesRegex(ValueError, "^history_guard_failed$"):
                    run_stream(descriptor(), source=source, sink=sink, before_batch=guard)
                if stage == "open":
                    self.assertFalse(source.opened)
                else:
                    self.assertTrue(source.closed)
                if stage in ("open", "read"):
                    self.assertEqual(source.consumed, 0)
                if stage != "finish":
                    self.assertEqual(sink.submissions, [])

    def test_invalid_field_types_shape_or_pk_order_never_complete(self):
        row = {"id": 1, "name": "n", "updated_at": 1}
        invalid = [{**row, "id": True}, {**row, "id": 1.0}, {**row, "id": None},
                   {**row, "name": 123}, {**row, "updated_at": None},
                   {**row, "updated_at": float("nan")}, {**row, "extra": "hidden"},
                   {"id": 1, "updated_at": 1}, None]
        for broken in invalid:
            with self.subTest(row=broken):
                sink, source = MemorySink(), MemorySource([broken])
                with self.assertRaisesRegex(ValueError, "^history_row_invalid$"):
                    run_stream(descriptor(), source=source, sink=sink, before_batch=lambda: None)
                self.assertTrue(source.closed)
                self.assertEqual(sink.submissions, [])
        for keys in ([1, 1], [2, 1]):
            with self.subTest(keys=keys):
                source = MemorySource([{**row, "id": key} for key in keys])
                with self.assertRaisesRegex(ValueError, "^history_pk_order_invalid$"):
                    run_stream(descriptor(), source=source, sink=MemorySink(), before_batch=lambda: None)
                self.assertTrue(source.closed)

    def test_unknown_or_incomplete_original_receipt_stops_without_resubmission(self):
        outcomes = [{"phase": "unknown", "receipt": None},
                    {"phase": "dispatching", "receipt": None},
                    {"phase": "denied", "receipt": None}]
        for change in ({"Status": "Publish Timeout"}, {"NumberLoadedRows": 0},
                       {"NumberLoadedRows": True}, {"NumberTotalRows": 2},
                       {"NumberFilteredRows": 1}, {"NumberUnselectedRows": 1},
                       {"LoadBytes": 0}, {"LoadBytes": True}, {"Label": "other"}):
            good = MemorySink().send("fixture", None, b"x\n")
            outcomes.append({**good, "receipt": {**good["receipt"], **change}})
        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                sink = MemorySink()
                source = MemorySource([{"id": 1, "name": "n", "updated_at": 1},
                                       {"id": 2, "name": "n", "updated_at": 2}])
                send = sink.send
                def failed_send(handle, key, body):
                    send(handle, key, body)
                    return outcome
                sink.send = failed_send
                with self.assertRaisesRegex(ValueError, "^history_receipt_invalid$"):
                    run_stream(descriptor(max_batch_rows=1), source=source, sink=sink,
                               before_batch=lambda: None)
                self.assertEqual(len(sink.submissions), 1)
                self.assertEqual(source.consumed, 1)
                self.assertTrue(source.closed)

    def test_decimal_and_float_use_stable_json_values_for_body_and_digest(self):
        frozen = descriptor(columns=(
            HistoryColumn("id", "integer", False),
            HistoryColumn("amount", "decimal", False),
            HistoryColumn("ratio", "float", False),
            HistoryColumn("updated_at", "integer", False),
        ))
        row = {"id": 1, "amount": Decimal("1.2300"), "ratio": 1.5, "updated_at": 10}
        sink = MemorySink()
        result = run_stream(frozen, source=MemorySource([row]), sink=sink, before_batch=lambda: None)
        canonical = "[1,\"1.2300\",1.5,10]\n".encode("utf-8")
        self.assertEqual(result.content_sha256, hashlib.sha256(canonical).hexdigest())
        self.assertEqual(sink.submissions[0][2],
                         b'{"id":1,"amount":"1.2300","ratio":1.5,"updated_at":10}\n')
        for broken in (Decimal("NaN"), float("nan"), float("inf")):
            with self.subTest(broken=broken):
                broken_row = {**row, "amount": broken} if isinstance(broken, Decimal) else {**row, "ratio": broken}
                with self.assertRaisesRegex(ValueError, "^history_row_invalid$"):
                    run_stream(frozen, source=MemorySource([broken_row]), sink=MemorySink(),
                               before_batch=lambda: None)

    def test_content_digest_applies_numeric_range_to_decimal_and_float(self):
        frozen = descriptor(columns=(
            HistoryColumn("id", "integer", False),
            HistoryColumn("amount", "decimal", False),
            HistoryColumn("ratio", "float", False),
            HistoryColumn("updated_at", "integer", False),
        ))
        source = MemorySource([{
            "id": 1, "amount": Decimal("1.2300"), "ratio": 1.5, "updated_at": 10,
        }])
        result = _content_digest(source, frozen, [
            {"kind": "numeric_range", "field": "amount", "minimum": 1, "maximum": 2},
            {"kind": "numeric_range", "field": "ratio", "minimum": 1, "maximum": 2},
        ], lambda: None)
        self.assertEqual(result["rows"], 1)
        double = replace(frozen, columns=tuple(
            replace(column, kind=_history_column_kind("double")) if column.name == "ratio" else column
            for column in frozen.columns))
        streamed = run_stream(double, source=MemorySource([{
            "id": 1, "amount": Decimal("1.2300"), "ratio": 1.5, "updated_at": 10,
        }]), sink=MemorySink(), before_batch=lambda: None)
        self.assertEqual(streamed.content_sha256, result["content_sha256"])
        broken = MemorySource([{
            "id": 1, "amount": Decimal("2.1"), "ratio": 1.5, "updated_at": 10,
        }])
        with self.assertRaisesRegex(ValueError, "^history_quality_numeric_range$"):
            _content_digest(broken, frozen, [
                {"kind": "numeric_range", "field": "amount", "minimum": 1, "maximum": 2},
            ], lambda: None)
        for value in (True, float("nan"), float("inf")):
            invalid = MemorySource([{
                "id": 1, "amount": Decimal("1.2"), "ratio": value, "updated_at": 10,
            }])
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "^history_content_type_invalid$"):
                _content_digest(invalid, frozen, [
                    {"kind": "numeric_range", "field": "ratio", "minimum": 1, "maximum": 2},
                ], lambda: None)

    def test_utf8_jsonl_bytes_also_bound_batches_and_single_row_overflow_fails(self):
        row = {"id": 1, "name": "数" * 100, "updated_at": 1}
        sink, source = MemorySink(), MemorySource([row, {**row, "id": 2}])
        result = run_stream(descriptor(max_batch_bytes=400), source=source, sink=sink,
                            before_batch=lambda: None)
        self.assertEqual((result.rows, result.batches), (2, 2))
        self.assertTrue(all(len(body) <= 400 for _, _, body in sink.submissions))
        source, sink = MemorySource([row]), MemorySink()
        with self.assertRaisesRegex(ValueError, "^history_row_too_large$"):
            run_stream(descriptor(max_batch_bytes=100), source=source, sink=sink,
                       before_batch=lambda: None)
        self.assertTrue(source.closed)
        self.assertEqual(sink.submissions, [])

    def test_bounded_batches_reach_sink_before_entire_source_is_consumed(self):
        source = MemorySource(({"id": i, "name": "n", "updated_at": i} for i in range(1000)))
        sink = MemorySink()
        send = sink.send
        def bounded_send(handle, batch, body):
            self.assertLessEqual(source.consumed, (batch.sequence + 1) * 128)
            self.assertLessEqual(len(body.splitlines()), 128)
            self.assertLessEqual(len(body), 1048576)
            return send(handle, batch, body)
        sink.send = bounded_send
        result = run_stream(descriptor(), source=source, sink=sink, before_batch=lambda: None)
        self.assertEqual((result.rows, result.batches), (1000, 8))
        self.assertEqual([key.sequence for _, key, _ in sink.submissions], list(range(8)))

    def test_eof_reports_exact_canonical_stream_without_returning_business_rows(self):
        frozen = descriptor()
        source = MemorySource([{"updated_at": 10, "name": "首单", "id": 1},
                               {"id": 2, "name": None, "updated_at": 11}])
        sink = MemorySink()
        result = run_stream(frozen, source=source, sink=sink, before_batch=lambda: None)
        self.assertEqual(asdict(result), {"rows": 2, "batches": 1, "source_eof": True,
            "content_sha256": "07a016757ec18145ff562eab946f72e0ca82df92687a7b257467e0bceef83b44"})
        self.assertIs(source.descriptor, frozen)
        self.assertTrue(source.closed)
        handle, key, body = sink.submissions[0]
        self.assertEqual((handle, key.partition, key.sequence), ("load-fixture", 0, 0))
        self.assertEqual(body, ('{"id":1,"name":"首单","updated_at":10}\n'
                                '{"id":2,"name":null,"updated_at":11}\n').encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
