import hashlib
import json
import subprocess
import unittest
import tempfile
from pathlib import Path
from datetime import timedelta
from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import patch, Mock, ANY
from types import ModuleType
from contextlib import redirect_stdout
import io
import os
import sys

from history_worker_readiness import probe_history_worker, refresh_worker_ready, validate_worker_ready


class HistoryReadinessTests(unittest.TestCase):
    def fixture(self):
        worker = {'id': 'a' * 64, 'name': 'owned-worker', 'image': 'sha256:' + 'b' * 64,
                  'started_at': '2026-11-15T00:00:00Z', 'restart_count': 0}
        raw = json.dumps({'worker': worker}).encode()
        inspected = {'Id': worker['id'], 'Name': '/' + worker['name'], 'Image': worker['image'],
                     'RestartCount': 0, 'State': {'Running': True, 'Pid': 123, 'StartedAt': worker['started_at']}, 'Hostname': 'owned-host'}
        key_hash = hashlib.sha256(b'public-key').hexdigest()
        report = {'schema': 'owned_schema', 'command_public_key_sha256': key_hash,
                  'node': 'celery@owned-host', 'queues': ['managed_history']}
        return raw, inspected, report, key_hash

    def invoke(self, inspected=None, report=None, after=None, failure=False):
        raw, default, expected, key_hash = self.fixture()
        inspected = inspected or default
        report = report or expected
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            self.assertTrue(0 < kwargs['timeout'] <= 2)
            self.assertNotIn('shell', kwargs)
            self.assertNotIn('public-key', ' '.join(argv))
            if failure:
                raise subprocess.TimeoutExpired(argv, 4)
            if argv[1] == 'inspect':
                value = after if len(calls) == 3 and after is not None else inspected
                return subprocess.CompletedProcess(argv, 0, json.dumps([value]), '')
            self.assertEqual(argv[:3], ['docker', 'exec', 'a' * 64])
            return subprocess.CompletedProcess(argv, 0, json.dumps(report), '')
        result = probe_history_worker(raw, expected_schema='owned_schema',
                                      expected_public_key_sha256=key_hash, runner=run)
        return result, calls

    def test_exact_live_schema_key_queue_and_identity(self):
        result, calls = self.invoke()
        self.assertEqual(len(calls), 3)
        self.assertEqual(result['queues'], ['managed_history'])
        self.assertEqual(result['history_network_receipt_sha256'], hashlib.sha256(self.fixture()[0]).hexdigest())
        code = calls[1][-1]
        self.assertIn('SELECT current_schema()', code)
        self.assertIn('active_queues()', code)
        self.assertIn('destination=[node]', code)
        self.assertNotIn('send_task', code)
        self.assertNotIn('public-key', json.dumps(result))

    def test_wrong_schema_key_node_or_queue_denied(self):
        for field, value in [('schema', 'public'), ('command_public_key_sha256', '0' * 64),
                             ('node', ''), ('queues', []), ('queues', ['managed_commands']),
                             ('queues', ['managed_history', 'managed_commands'])]:
            report = self.fixture()[2]
            report[field] = value
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'history_worker_readiness_probe_mismatch'):
                self.invoke(report=report)

    def test_container_change_before_or_during_probe_denied(self):
        for field, value in [('Id', 'c' * 64), ('Image', 'sha256:' + 'd' * 64),
                             ('RestartCount', 1), ('Name', '/another')]:
            changed = deepcopy(self.fixture()[1]); changed[field] = value
            for when in ('before', 'after'):
                with self.subTest(field=field, when=when), self.assertRaisesRegex(ValueError, 'history_worker_readiness_identity_changed'):
                    self.invoke(**{'inspected' if when == 'before' else 'after': changed})
        changed = deepcopy(self.fixture()[1]); changed['State']['StartedAt'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'history_worker_readiness_identity_changed'):
            self.invoke(after=changed)

    def test_invalid_or_drifting_pid_is_denied(self):
        for pid in (0, -1, True, '123', None, 124):
            changed=deepcopy(self.fixture()[1]);changed['State']['Pid']=pid
            with self.subTest(pid=pid),self.assertRaisesRegex(ValueError,'history_worker_readiness_identity_changed'):
                self.invoke(after=changed)

    def test_timeout_does_not_expose_process_output(self):
        with self.assertRaisesRegex(ValueError, '^history_worker_readiness_probe_unavailable$'):
            self.invoke(failure=True)


class ContinuousReadinessTests(HistoryReadinessTests):
    def test_warm_session_is_reused_with_fresh_receipt_challenges(self):
        raw, inspected, report, key_hash = self.fixture()
        class Session:
            def __init__(self): self.bindings=[]
            def request(self, binding, *, deadline):
                self.bindings.append(binding)
                return report
        session = Session()
        def run(argv, **kwargs):
            self.assertEqual(argv[1], 'inspect')
            return subprocess.CompletedProcess(argv,0,json.dumps([inspected]),'')
        for _ in range(3):
            result = probe_history_worker(raw, expected_schema='owned_schema', expected_public_key_sha256=key_hash, runner=run, session=session)
            self.assertEqual(result['queues'], ['managed_history'])
        self.assertEqual(len(session.bindings), 3)
        self.assertEqual(session.bindings[0]['receipt_sha256'], hashlib.sha256(raw).hexdigest())


    def test_refresh_entry_timestamp_and_deadline_include_binding_and_publication(self):
        from history_worker_readiness import ReadinessStream, _binding
        raw, inspected, report, key_hash=self.fixture()
        t0=datetime(2026,11,15,tzinfo=timezone.utc)
        for delay in (.8, 1.999, 2.0, 2.01):
            with self.subTest(delay=delay), tempfile.TemporaryDirectory() as directory:
                runtime=Path(directory)
                request={'schema':'owned_schema','command_public_key':'public-key'}
                armed={'format':'history-worker-armed/v1','schema':'owned_schema','worker':'owned-worker',
                       'worker_image':'sha256:'+'b'*64,'command_public_key_sha256':key_hash,
                       'history_network_receipt_sha256':hashlib.sha256(raw).hexdigest()}
                for name,value in [('history-schema-request.json',request),('history-worker-armed.json',armed)]:
                    (runtime/name).write_text(json.dumps(value))
                (runtime/'history-network-receipt.json').write_bytes(raw)
                session=Mock();session.request.return_value=report
                clock=Mock(return_value=10)
                date=Mock();date.now.side_effect=lambda zone:t0+timedelta(seconds=clock.return_value-10)
                date.fromisoformat=datetime.fromisoformat
                def delayed_binding(path):
                    clock.return_value += delay
                    return _binding(path)
                def run(argv,**kwargs):return subprocess.CompletedProcess(argv,0,json.dumps([inspected]),'')
                with ReadinessStream(runtime,runner=run,session_factory=Mock(return_value=session)) as stream:
                    with patch('history_worker_readiness.time.monotonic',clock),patch('history_worker_readiness.datetime',date),patch('history_worker_readiness._binding',delayed_binding):
                        if delay>=2:
                            with self.assertRaises(ValueError):stream.refresh()
                            self.assertFalse((runtime/'history-worker-ready.json').exists())
                        else:
                            ready=stream.refresh()
                            self.assertEqual(ready['observed_at'],t0.isoformat())
                            self.assertEqual(session.request.call_args.kwargs['deadline'],12)
                            original_write=Path.write_text
                            def slow_write(path,*args,**kwargs):
                                result=original_write(path,*args,**kwargs)
                                if path.name=='history-worker-ready.json.tmp': clock.return_value=12.01
                                return result
                            clock.return_value=10
                            with patch.object(Path,'write_text',slow_write),self.assertRaises(ValueError):
                                stream.refresh()
                            self.assertFalse((runtime/'history-worker-ready.json').exists())

    def test_exit_revokes_artifact_and_releases_lock_even_if_session_close_fails(self):
        from history_worker_readiness import ReadinessStream
        from history_probe_session import RuntimeWriterLock
        with tempfile.TemporaryDirectory() as directory:
            runtime=Path(directory)
            destination=runtime/'history-worker-ready.json'
            destination.write_text('{}')
            stream=ReadinessStream(runtime)
            stream.lock.__enter__()
            stream.session=Mock()
            stream.session.close.side_effect=ValueError('history_probe_session_unavailable')
            with self.assertRaises(ValueError): stream.__exit__(None,None,None)
            self.assertFalse(destination.exists())
            with RuntimeWriterLock(runtime/'history-worker-ready.lock'): pass

    def test_public_stream_warms_once_and_closes_on_binding_drift(self):
        from history_worker_readiness import ReadinessStream
        raw, inspected, report, key_hash = self.fixture()
        with tempfile.TemporaryDirectory() as directory:
            runtime=Path(directory)
            request={'schema':'owned_schema','command_public_key':'public-key'}
            armed={'format':'history-worker-armed/v1','schema':'owned_schema','worker':'owned-worker',
                   'worker_image':'sha256:'+'b'*64,'command_public_key_sha256':key_hash,
                   'history_network_receipt_sha256':hashlib.sha256(raw).hexdigest()}
            for name,value in [('history-schema-request.json',request),('history-worker-armed.json',armed)]:
                (runtime/name).write_text(json.dumps(value))
            (runtime/'history-network-receipt.json').write_bytes(raw)
            session=Mock(); session.request.return_value=report
            def run(argv,**kwargs): return subprocess.CompletedProcess(argv,0,json.dumps([inspected]),'')
            factory=Mock(return_value=session)
            with ReadinessStream(runtime,runner=run,session_factory=factory) as stream:
                for _ in range(3): stream.refresh()
                with self.assertRaisesRegex(ValueError,'history_probe_writer_locked'):
                    with ReadinessStream(runtime,runner=run,session_factory=factory): pass
                self.assertTrue((runtime/'history-worker-ready.json').exists())
                factory.assert_called_once()
                self.assertEqual(session.request.call_count,3)
                (runtime/'history-worker-armed.json').unlink()
                with self.assertRaises(ValueError): stream.refresh()
                self.assertFalse((runtime/'history-worker-ready.json').exists())
                session.close.assert_called()


class CadenceTests(unittest.TestCase):
    def test_fixed_start_grid_skips_overruns_and_recovers_without_hot_loop(self):
        from history_worker_readiness import watch_readiness
        clock=Mock(); clock.return_value=0
        starts=[]
        class Stream:
            session=True
            def refresh(self):
                starts.append(clock.return_value)
                clock.return_value += [0.1,1.2,.1][len(starts)-1]
                if len(starts)==2:
                    self.session=None
                    raise ValueError('failed')
            def warm(self): self.session=True
        def sleep(delay):
            clock.return_value += delay
            if len(starts)==3: raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            watch_readiness(Stream(),clock=clock,sleep=sleep)
        self.assertEqual(starts,[0,.5,2.0])


class ProbeProtocolTests(unittest.TestCase):
    def test_exec_protocol_targets_only_actual_hostname_and_queries_current_schema(self):
        from history_worker_readiness import _PROBE
        db = Mock()
        db.scalar.return_value = 'owned_schema'
        session = Mock()
        session.__enter__ = Mock(return_value=db)
        session.__exit__ = Mock(return_value=False)
        inspector = Mock()
        inspector.active_queues.return_value = {'celery@owned-host': [{'name': 'managed_history'}]}
        celery = Mock()
        celery.control.inspect.return_value = inspector
        modules = {}
        for name, attrs in [('sqlalchemy', {'text': lambda sql: sql}),
                            ('app.db', {'Session': lambda: session}),
                            ('app.celery_app', {'celery': celery})]:
            module = ModuleType(name); module.__dict__.update(attrs); modules[name] = module
        with patch.dict(sys.modules, modules), patch('socket.gethostname', return_value='owned-host'), \
                patch.dict(os.environ, {'COMMAND_PUBLIC_KEY': 'public-key'}):
            output = io.StringIO()
            with redirect_stdout(output):
                exec(_PROBE, {})
            report = json.loads(output.getvalue())
            self.assertEqual(report['schema'], 'owned_schema')
            self.assertNotIn('public-key', output.getvalue())
            db.scalar.assert_called_once_with('SELECT current_schema()')
            celery.control.inspect.assert_called_once_with(destination=['celery@owned-host'], timeout=1)
            inspector.active_queues.assert_called_once_with()
            for reply in (None, {}, {'celery@other': [{'name': 'managed_history'}]},
                          {'celery@owned-host': [], 'celery@other': []}):
                inspector.active_queues.return_value = reply
                with self.subTest(reply=reply), self.assertRaisesRegex(RuntimeError, '^history_consumer_unavailable$'):
                    exec(_PROBE, {})

    def test_stream_child_reads_new_transaction_and_queues_for_every_seq(self):
        from history_worker_readiness import _STREAM_PROBE
        session=Mock()
        db=Mock(); db.scalar.side_effect=['owned_schema','changed_schema']
        session.__enter__=Mock(return_value=db);session.__exit__=Mock(return_value=False)
        factory=Mock(return_value=session)
        celery=Mock()
        inspector=celery.control.inspect.return_value
        inspector.active_queues.side_effect=[{'celery@owned-host':[{'name':'managed_history'}]},
                                            {'celery@owned-host':[{'name':'managed_commands'}]}]
        modules={}
        for name,attrs in [('sqlalchemy',{'text':lambda sql:sql}),('app.db',{'Session':factory}),('app.celery_app',{'celery':celery})]:
            module=ModuleType(name);module.__dict__.update(attrs);modules[name]=module
        challenges=''.join(json.dumps({'nonce':'a'*64,'seq':seq,'binding':{'receipt_sha256':str(seq)}})+'\n' for seq in [1,2])
        output=io.StringIO()
        with patch.dict(sys.modules,modules),patch('socket.gethostname',return_value='owned-host'),patch('sys.stdin',io.StringIO(challenges)),redirect_stdout(output):
            exec(_STREAM_PROBE,{})
        lines=[json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(lines[0],{'type':'ready','protocol':'history-probe/v1'})
        self.assertEqual([line['result']['schema'] for line in lines[1:]],['owned_schema','changed_schema'])
        self.assertEqual([line['result']['queues'] for line in lines[1:]],[['managed_history'],['managed_commands']])
        self.assertEqual(factory.call_count,2)
        self.assertEqual(db.scalar.call_count,2)
        self.assertEqual(inspector.active_queues.call_count,2)
        self.assertEqual(db.execute.call_count,4)

    def test_network_watcher_publishes_only_armed_and_always_stops_reader(self):
        import watch_history_worker as watcher
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory); control = runtime / 'history-owned' / 'control'; control.mkdir(parents=True)
            state = {'schema': 'owned_schema', 'command_public_key': 'public-key',
                     'worker': 'owned-worker', 'worker_image': 'sha256:' + 'b' * 64}
            (control.parent / 'state.json').write_text(json.dumps(state))
            for filename, value in [('environment.json', {}), ('history-deployment.json', {'resources': {'l2-target': {}}}),
                                    ('history-network-receipt.json', {}), ('network-receipt.json', {}),
                                    ('manifest.json', {'resources': {'l2-target': {}}}), ('witness.json', {}),
                                    ('history-witness.json', {})]:
                (runtime / filename).write_text(json.dumps(value))
            argv = ['watch_history_worker.py', '--environment', str(runtime / 'environment.json')]
            with patch('sys.argv', argv), patch.dict(os.environ), \
                    patch.object(watcher, 'static_receipt', return_value={}), \
                    patch.object(watcher, 'start_reader', return_value='reader'), \
                    patch.object(watcher, 'stop_reader') as stop, \
                    patch.object(watcher, 'verify_live_network'), patch.object(watcher, 'verify_history_network'), \
                    patch.object(watcher, 'once'), patch.object(watcher.time, 'sleep', side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt), redirect_stdout(io.StringIO()):
                    watcher.main()
                stop.assert_called_once_with('reader')
            self.assertTrue((control / 'armed').is_file())
            armed = json.loads((runtime / 'history-worker-armed.json').read_bytes())
            self.assertEqual(armed['format'], 'history-worker-armed/v1')
            self.assertEqual(armed['command_public_key_sha256'], hashlib.sha256(b'public-key').hexdigest())
            self.assertFalse((runtime / 'history-worker-ready.json').exists())


class ReadyArtifactTests(HistoryReadinessTests):
    def test_host_writer_and_consumer_use_current_receipt_and_short_ttl(self):
        ready, _ = self.invoke()
        raw = self.fixture()[0]
        handshake = {'schema': 'owned_schema', 'command_public_key': 'public-key'}
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            (runtime / 'history-schema-request.json').write_text(json.dumps(handshake))
            (runtime / 'history-network-receipt.json').write_bytes(raw)
            armed = {'format': 'history-worker-armed/v1', 'schema': handshake['schema'],
                     'command_public_key_sha256': self.fixture()[3], 'worker': 'owned-worker',
                     'worker_image': 'sha256:' + 'b' * 64,
                     'history_network_receipt_sha256': hashlib.sha256(raw).hexdigest()}
            (runtime / 'history-worker-armed.json').write_text(json.dumps(armed))
            with patch('history_worker_readiness.probe_history_worker', return_value=ready) as probe:
                self.assertEqual(refresh_worker_ready(runtime), ready)
                probe.assert_called_once_with(raw, expected_schema='owned_schema',
                                              expected_public_key_sha256=self.fixture()[3], runner=None, deadline=ANY, observed_at=ANY)
            observed = datetime.fromisoformat(ready['observed_at'])
            self.assertEqual(validate_worker_ready(runtime, handshake, now=observed), ready)
            for now in (observed + timedelta(seconds=2.001), observed - timedelta(seconds=.001)):
                with self.assertRaisesRegex(ValueError, '^history_worker_ready_invalid_or_stale$'):
                    validate_worker_ready(runtime, handshake, now=now)
            # A previously trusted artifact cannot authorize a changed receipt.
            (runtime / 'history-network-receipt.json').write_bytes(raw + b' ')
            with self.assertRaisesRegex(ValueError, '^history_worker_ready_invalid_or_stale$'):
                validate_worker_ready(runtime, handshake, now=observed)
            # Failed host proof removes its own former ready marker.
            with self.assertRaisesRegex(ValueError, '^history_worker_readiness_not_ready$'):
                refresh_worker_ready(runtime)
            self.assertFalse((runtime / 'history-worker-ready.json').exists())

    def test_legacy_or_self_claimed_ready_cannot_satisfy_consumer(self):
        ready, _ = self.invoke()
        handshake = {'schema': 'owned_schema', 'command_public_key': 'public-key'}
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            (runtime / 'history-network-receipt.json').write_bytes(self.fixture()[0])
            (runtime / 'history-schema-ready.json').write_text(json.dumps(handshake))
            with self.assertRaisesRegex(ValueError, '^history_worker_ready_invalid_or_stale$'):
                validate_worker_ready(runtime, handshake)
            for field, value in [('format', 'history-worker-armed/v1'), ('schema', 'public'),
                                 ('command_public_key_sha256', '0' * 64), ('worker', {}),
                                 ('queues', ['managed_commands']), ('history_network_receipt_sha256', '0' * 64)]:
                changed = {**ready, field: value}
                (runtime / 'history-worker-ready.json').write_text(json.dumps(changed))
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, '^history_worker_ready_invalid_or_stale$'):
                    validate_worker_ready(runtime, handshake, now=datetime.fromisoformat(ready['observed_at']))


if __name__ == '__main__':
    unittest.main()
