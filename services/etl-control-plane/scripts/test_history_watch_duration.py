"""CLI lifecycle tests using simulated network adapters; no Docker/real-proof claim."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import watch_history_worker as watcher


class HistoryWatchDurationTests(unittest.TestCase):
    def invoke(self, extra, *, fail=False, cost=.05, competing_writer=False):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            control = root / 'history-owned' / 'control'
            control.mkdir(parents=True)
            (root / 'environment.json').write_text('{}')
            (root / 'history-owned' / 'state.json').write_text(json.dumps({
                'schema': 'test_schema', 'command_public_key': 'test-public-key',
                'worker': 'test-worker', 'worker_image': 'test-image'}))
            (root / 'history-deployment.json').write_text(json.dumps({'resources': {'l2-target': {}}}))
            (root / 'manifest.json').write_text(json.dumps({'resources': {'l2-target': {}}}))
            for name in ['history-network-receipt.json', 'network-receipt.json', 'witness.json']:
                (root / name).write_text('{}')
            reader = root / 'simulated-reader'
            clock = [0.0]
            observations = []
            def start(_):
                reader.write_text('temporary reader resource')
                return reader
            def stop(resource):
                resource.unlink()
            def observe(entry, raw, destination, resource):
                if fail:
                    raise ValueError('simulated_network_failure')
                observations.append(clock[0])
                destination.write_text('{}')
                clock[0] += cost
            def sleep(seconds):
                self.assertGreater(seconds, 0, "watch must wait rather than busy-loop")
                clock[0] += seconds
                if clock[0] > 3:
                    raise RuntimeError('test_watch_did_not_stop')
            stack.enter_context(patch.object(watcher, 'time', SimpleNamespace(
                monotonic=lambda: clock[0], sleep=sleep)))
            for name, function in [('start_reader', start), ('stop_reader', stop),
                                   ('once', observe), ('static_receipt', lambda *_: {}),
                                   ('verify_live_network', lambda *a, **k: None),
                                   ('verify_history_network', lambda *a, **k: None)]:
                stack.enter_context(patch.object(watcher, name, function))
            stack.enter_context(patch.object(sys, 'argv', ['watch_history_worker', '--environment',
                                                          str(root / 'environment.json'), *extra]))
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(io.StringIO()))
            if competing_writer:
                stack.enter_context(watcher.RuntimeWriterLock(root / 'history-witness.json.lock'))
            try:
                result = watcher.main()
            finally:
                self.assertFalse(reader.exists(), 'temporary reader must be released on every exit')
            self.assertTrue((root / 'history-worker-armed.json').is_file())
            return result, observations, clock[0]

    def test_network_writer_lock_rejects_worker_before_reader_start(self):
        with self.assertRaisesRegex(ValueError, 'history_probe_writer_locked'):
            self.invoke(['--duration-seconds', '.5'], competing_writer=True)

    def test_network_failure_releases_reader_and_remains_failure(self):
        with self.assertRaisesRegex(ValueError, 'simulated_network_failure'):
            self.invoke(['--duration-seconds', '.5'], fail=True)

    def test_default_keeps_watching_until_external_failure_and_cleans_up(self):
        with self.assertRaisesRegex(RuntimeError, 'test_watch_did_not_stop'):
            self.invoke([])

    def test_invalid_durations_are_rejected_before_starting_reader(self):
        for value in ['0', '-1', 'nan', 'inf', '-inf']:
            with self.subTest(value=value), self.assertRaises(SystemExit) as raised:
                self.invoke(['--duration-seconds='+value])
            self.assertEqual(raised.exception.code, 2)

    def test_duration_returns_normally_and_releases_reader(self):
        result, observations, elapsed = self.invoke(['--duration-seconds', '.5'])
        self.assertIsNone(result)
        self.assertEqual(observations, [0, .2, .4])
        self.assertGreaterEqual(elapsed, .5)
        self.assertLessEqual(elapsed, .7)

    def test_slow_round_skips_missed_slots_without_catchup(self):
        _, observations, _ = self.invoke(['--duration-seconds', '1.3'], cost=.45)
        self.assertEqual(observations, [0, .6000000000000001, 1.2000000000000002])


if __name__ == '__main__':
    unittest.main()
