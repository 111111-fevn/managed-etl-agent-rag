"""Docker-free tests at the public once/watch transport and clock seams."""
import copy
import hashlib
import json
import tempfile
import unittest
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import watch_history_network_witness as watcher
from app.history_network import canonical, history_firewall_rules, relay_firewall_rules, verify_history_network
from verify_history_network_fixtures import fixture


def relay_receipt():
    binding, receipt, _ = fixture()
    entry = copy.deepcopy(binding)
    receipt['relays'] = {}
    targets = [
        ('postgres', 'history-relay-postgres', 'etl-agent-postgres-1', '172.19.0.2', 5432, 'etl-agent_default'),
        ('redis', 'history-relay-redis', 'etl-agent-redis-1', '172.19.0.3', 6379, 'etl-agent_default'),
        ('doris_sql', 'history-relay-sql', 'etl-connector-doris', '172.19.0.5', 9030, 'etl-agent_default'),
        ('doris_backend', 'history-relay-backend', 'etl-connector-doris', '172.20.0.10', 8040, 'etl-connectors'),
    ]
    endpoint = receipt['worker']['networks']['history-private']
    for role, name, upstream, host, port, bridge in targets:
        other = {**endpoint, 'NetworkID': bridge, 'IPAddress': '172.19.0.99'}
        relay = {
            'id': name, 'name': name, 'image': 'sha256:' + '9' * 64, 'started_at': 'now',
            'running': True, 'restart_count': 0, 'privileged': False, 'cap_add': [], 'cap_drop': ['ALL'],
            'security_opt': ['no-new-privileges:true'], 'readonly_rootfs': True, 'pid_mode': '',
            'ipc_mode': 'private', 'network_mode': 'history-private', 'devices': [],
            'command': ['--listen-port', str(port), '--upstream-host', host, '--upstream-port', str(port)],
            'entrypoint': ['python', '/opt/history/history_tcp_relay.py'], 'user': 'relay',
            'mounts': [], 'ports': {},
            'networks': {'history-private': {**endpoint, 'IPAddress': receipt['allowlist'][role]['host']}, bridge: other},
            'forbidden_env': False, 'upstream_endpoint': {'host': host, 'port': port},
            'upstream': {'id': upstream, 'name': upstream, 'image': 'sha256:upstream', 'started_at': 'now',
                         'running': True, 'restart_count': 0, 'networks': {bridge: {**other, 'IPAddress': host}}},
        }
        relay['firewall'] = {'netns': 'net:[123]', 'policy': 'history-egress/v1',
            'rules_sha256': hashlib.sha256(relay_firewall_rules(relay, receipt['network']).encode()).hexdigest()}
        receipt['relays'][role] = relay
    doris_networks = {**receipt['relays']['doris_sql']['upstream']['networks'],
                      **receipt['relays']['doris_backend']['upstream']['networks']}
    for role in ('doris_sql', 'doris_backend'):
        receipt['relays'][role]['upstream']['networks'] = copy.deepcopy(doris_networks)
    receipt['firewall']['rules_sha256'] = hashlib.sha256(history_firewall_rules(receipt['allowlist']).encode()).hexdigest()
    raw = canonical(receipt)
    entry['network_receipt_sha256'] = hashlib.sha256(raw).hexdigest()
    return entry, raw, receipt


class VirtualClock:
    def __init__(self):
        self.elapsed = 0.
    def monotonic(self):
        return self.elapsed
    def now(self):
        return datetime(2026, 11, 15, 2, tzinfo=timezone.utc) + timedelta(seconds=self.elapsed)
    def sleep(self, seconds):
        self.elapsed += seconds


class FakeTransport:
    def __init__(self, receipt, clock):
        self.receipt, self.clock = receipt, clock
        self.containers, self.sessions, self.rounds = {}, [], []
        self.stage = {'before': set(), 'data': set(), 'after': set()}
        self.identity_reads = 0
        self.cost = .1
        self.drift = None
        self.failure = None
    def run(self, args, *, deadline=None):
        if args[0] == 'run':
            assert '--read-only' in args
            assert args[args.index('--cap-drop') + 1] == 'ALL'
            assert args[args.index('--cap-add') + 1] == 'NET_ADMIN'
            assert args[args.index('--security-opt') + 1] == 'no-new-privileges:true'
            name = args[args.index('--name') + 1]
            self.containers[name] = args[args.index('--network') + 1].removeprefix('container:')
            return name
        if args[:2] == ['rm', '-f']:
            for name in args[2:]:
                self.containers.pop(name, None)
            return ''
        if args[0] == 'inspect':
            worker = args[-1] == self.receipt['worker']['name']
            field = 'worker' if worker else 'relays'
            phase = 'before' if field not in self.stage['before'] else 'after'
            if phase == 'after':
                assert len(self.stage['data']) == 6, 'after started before all data completed'
            self.stage[phase].add(field)
            self.clock.elapsed += self.cost
            if worker:
                row = copy.deepcopy(self.receipt['worker'])
                row.pop('tools_image_id'); row.pop('has_signing_key')
                row['signing_key_present'] = ''
                row['mounts'] = [{'Destination': m['destination'], 'Source': m['source'], 'RW': m['rw'], 'Type': m['type']} for m in row['mounts']]
                if self.drift == 'worker' and phase == 'after': row['restart_count'] += 1
                return json.dumps(row)
            rows = {}
            for relay in self.receipt['relays'].values():
                row = copy.deepcopy(relay)
                upstream = row.pop('upstream'); row.pop('upstream_endpoint'); row.pop('firewall')
                row['forbidden_env'] = ''
                rows[row['name']] = row; rows[upstream['name']] = upstream
            if self.drift == 'upstream' and phase == 'after': rows['etl-connector-doris']['restart_count'] += 1
            names = args[3:]
            assert len(names) == len(set(names)), 'duplicate inspect request'
            return '\n'.join(json.dumps(rows[name]) for name in names)
        if args[:2] == ['image', 'inspect']:
            phase = 'before' if 'tools' not in self.stage['before'] else 'after'
            self.stage[phase].add('tools')
            self.identity_reads += 1
            return json.dumps(self.receipt['worker']['tools_image_id'])
        if args[:2] == ['network', 'inspect']:
            assert self.stage['before'] == {'worker', 'relays', 'tools'}
            self.stage['data'].add('network')
            return json.dumps(self.receipt['network'])
        raise AssertionError(args)
    def open_session(self, argv):
        owner = self
        name = argv[3]
        role = next((role for role, relay in self.receipt['relays'].items() if relay['id'] == self.containers[name]), 'worker')
        class Session:
            closed = False
            seq = 0
            def send(self, binding, *, deadline):
                assert owner.stage['before'] == {'worker', 'relays', 'tools'}, 'challenge before before barrier'
                self.seq += 1
                assert binding['namespace'] == role
                assert len(binding['receipt_sha256']) == 64
                owner.rounds.append((role, self.seq, binding))
            def receive(self, *, deadline):
                if owner.failure == role: raise ValueError('readonly_probe_failed')
                owner.stage['data'].add(role)
                row = copy.deepcopy(owner.receipt['firewall'] if role == 'worker' else owner.receipt['relays'][role]['firewall'])
                if owner.drift == 'firewall' and role == 'worker': row['rules_sha256'] = '0' * 64
                return row
            def close(self): self.closed = True
        session = Session()
        self.sessions.append(session)
        return session
    def next_round(self, record):
        assert self.stage['after'] == {'worker', 'relays', 'tools'}
        self.stage = {'before': set(), 'data': set(), 'after': set()}


class WitnessStreamTests(unittest.TestCase):
    def test_multiple_rounds_remain_fresh_without_restarting_readers(self):
        entry, raw, receipt = relay_receipt()
        clock = VirtualClock(); transport = FakeTransport(receipt, clock)
        records = []
        with tempfile.TemporaryDirectory() as directory:
            witness = Path(directory) / 'witness.json'
            def published(record):
                if records:
                    previous_age = (clock.now() - datetime.fromisoformat(records[-1]['observed_at'])).total_seconds()
                    self.assertLess(previous_age, 2, 'previous artifact must stay fresh until atomic replacement')
                records.append(record)
                verify_history_network(entry, raw, witness_path=str(witness), now=clock.now())
                transport.next_round(record)
            watcher.watch(entry, raw, witness, interval=.5, rounds=6,
                          transport=transport, clock=clock, on_record=published)
            self.assertEqual(len(records), 6)
            self.assertEqual(len(transport.sessions), 5)
            self.assertEqual(len(transport.rounds), 30)
            self.assertTrue(all(session.closed for session in transport.sessions))
            self.assertFalse(transport.containers)
            self.assertEqual(transport.identity_reads, 12)
            self.assertLess(clock.elapsed, 4)
            self.assertEqual(records[0]['observed_at'], '2026-11-15T02:00:00+00:00')
            starts = [datetime.fromisoformat(record['observed_at']) for record in records]
            self.assertEqual([(value - starts[0]).total_seconds() for value in starts], [0, .5, 1, 1.5, 2, 2.5])

    def test_round_longer_than_interval_skips_slots_and_keeps_previous_fresh(self):
        entry, raw, receipt = relay_receipt()
        clock = VirtualClock(); transport = FakeTransport(receipt, clock)
        transport.cost = .2  # .8 second full observation; .5 second cadence skips a slot
        starts = []
        def published(record):
            if starts:
                self.assertLess(clock.elapsed - starts[-1], 2)
            starts.append((datetime.fromisoformat(record['observed_at']) - datetime(2026, 11, 15, 2, tzinfo=timezone.utc)).total_seconds())
            transport.next_round(record)
        with tempfile.TemporaryDirectory() as directory:
            watcher.watch(entry, raw, Path(directory) / 'witness.json', interval=.5, rounds=4,
                          transport=transport, clock=clock, on_record=published)
        self.assertEqual(starts, [0, 1, 2, 3])

    def test_total_two_second_boundary_never_replaces_previous_witness(self):
        entry, raw, receipt = relay_receipt()
        clock = VirtualClock(); transport = FakeTransport(receipt, clock)
        transport.cost = .5  # four full identity reads consume exactly two seconds
        with tempfile.TemporaryDirectory() as directory:
            witness = Path(directory) / 'witness.json'
            witness.write_bytes(b'previous')
            with self.assertRaisesRegex(ValueError, 'history_network_observation_too_slow'):
                watcher.watch(entry, raw, witness, rounds=1, transport=transport, clock=clock)
            self.assertEqual(witness.read_bytes(), b'previous')
            self.assertFalse(witness.with_name('witness.json.tmp').exists())
        self.assertFalse(transport.containers)
        self.assertTrue(all(session.closed for session in transport.sessions))

    def test_readonly_failure_identity_drift_and_firewall_drift_never_publish(self):
        for fault in ('worker', 'upstream', 'firewall', 'readonly'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                entry, raw, receipt = relay_receipt()
                clock = VirtualClock(); transport = FakeTransport(receipt, clock)
                transport.drift = fault
                if fault == 'readonly': transport.failure = 'doris_sql'
                witness = Path(directory) / 'witness.json'
                witness.write_bytes(b'previous')
                with self.assertRaises(ValueError):
                    watcher.watch(entry, raw, witness, rounds=1, transport=transport, clock=clock)
                self.assertEqual(witness.read_bytes(), b'previous')
                self.assertFalse(transport.containers)
                self.assertTrue(all(session.closed for session in transport.sessions))

    def test_partial_reader_and_partial_session_startup_clean_every_owned_resource(self):
        for failure in ('container', 'session'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                entry, raw, receipt = relay_receipt()
                clock = VirtualClock(); transport = FakeTransport(receipt, clock)
                run, open_session = transport.run, transport.open_session
                def failing_run(args, *, deadline=None):
                    result = run(args, deadline=deadline)
                    if args[0] == 'run' and len(transport.containers) == 3 and failure == 'container':
                        raise ValueError('startup_failed')
                    return result
                def failing_session(argv):
                    if len(transport.sessions) == 3 and failure == 'session':
                        raise ValueError('startup_failed')
                    return open_session(argv)
                transport.run, transport.open_session = failing_run, failing_session
                with self.assertRaisesRegex(ValueError, 'startup_failed'):
                    watcher.watch(entry, raw, Path(directory) / 'witness.json', rounds=1,
                                  transport=transport, clock=clock)
                self.assertFalse(transport.containers)
                self.assertTrue(all(session.closed for session in transport.sessions))

    def test_all_session_closes_begin_together_then_one_bounded_container_remove(self):
        entry, raw, receipt = relay_receipt()
        clock = VirtualClock(); transport = FakeTransport(receipt, clock)
        barrier = threading.Barrier(5)
        removals = []
        run, open_session = transport.run, transport.open_session
        def bounded_close_session(argv):
            session = open_session(argv)
            def close():
                barrier.wait(timeout=1)
                session.closed = True
            session.close = close
            return session
        def bounded_run(args, *, deadline=None):
            if args[:2] == ['rm', '-f']:
                self.assertTrue(all(session.closed for session in transport.sessions))
                self.assertIsNotNone(deadline)
                self.assertLessEqual(deadline - time.monotonic(), 2)
                removals.append(args[2:])
            return run(args, deadline=deadline)
        transport.open_session, transport.run = bounded_close_session, bounded_run
        with tempfile.TemporaryDirectory() as directory:
            watcher.watch(entry, raw, Path(directory) / 'witness.json', rounds=1, transport=transport, clock=clock)
        self.assertEqual(len(removals), 1)
        self.assertEqual(len(removals[0]), 5)

    def test_failed_session_close_still_removes_all_readers_and_reports_failure(self):
        entry, raw, receipt = relay_receipt()
        clock = VirtualClock(); transport = FakeTransport(receipt, clock)
        open_session = transport.open_session
        def failing_session(argv):
            session = open_session(argv)
            def close():
                session.closed = True
                raise RuntimeError('close_failed')
            session.close = close
            return session
        transport.open_session = failing_session
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError, 'history_network_reader_cleanup_failed'):
                watcher.watch(entry, raw, Path(directory) / 'witness.json', rounds=1, transport=transport, clock=clock)
        self.assertFalse(transport.containers)
        self.assertTrue(all(session.closed for session in transport.sessions))

    def test_competing_watcher_is_rejected_before_starting_its_readers(self):
        entry, raw, receipt = relay_receipt()
        clock = VirtualClock(); transport = FakeTransport(receipt, clock)
        competitor = FakeTransport(receipt, clock)
        with tempfile.TemporaryDirectory() as directory:
            witness = Path(directory) / 'witness.json'
            def published(record):
                with self.assertRaisesRegex(ValueError, 'history_probe_writer_locked'):
                    watcher.watch(entry, raw, witness, rounds=1, transport=competitor, clock=clock)
            watcher.watch(entry, raw, witness, rounds=1, transport=transport, clock=clock, on_record=published)
        self.assertFalse(competitor.containers)
        self.assertFalse(competitor.sessions)

    def test_real_timeout_and_eof_close_every_started_child_and_reader(self):
        from history_probe_session import ProbeSession, CHILD_LOOP
        for source in ('import time\ndef probe(binding): time.sleep(3); return {}\n' + CHILD_LOOP,
                       'import json,sys\nprint(json.dumps({"type":"ready","protocol":"history-probe/v1"}),flush=True)\nsys.stdin.readline()\n'):
            with self.subTest(source=source[:20]), tempfile.TemporaryDirectory() as directory:
                entry, raw, receipt = relay_receipt()
                clock = watcher.SystemClock(); clock.elapsed = 0
                transport = FakeTransport(receipt, clock)
                children = []
                def open_session(argv):
                    session = ProbeSession([sys.executable, '-u', '-c', source], startup_timeout=2)
                    children.append(session)
                    return session
                transport.open_session = open_session
                reader = watcher.start_reader(receipt, transport=transport)
                try:
                    with self.assertRaisesRegex(ValueError, 'history_probe'):
                        watcher.observe(receipt, reader, deadline=time.monotonic() + .08)
                finally:
                    watcher.stop_reader(reader)
                self.assertEqual(len(children), 5)
                self.assertTrue(all(child.process.poll() is not None for child in children))
                self.assertTrue(all(not thread.is_alive() for child in children for thread in child._threads))
                self.assertFalse(transport.containers)

    def test_real_child_loop_reads_both_stacks_again_for_every_namespace_and_sequence(self):
        from history_probe_session import ProbeSession
        entry, raw, receipt = relay_receipt()
        clock = watcher.SystemClock()
        clock.elapsed = 0
        transport = FakeTransport(receipt, clock)
        processes = []
        with tempfile.TemporaryDirectory() as directory:
            logs = {role: Path(directory) / (role + '.jsonl') for role in ('worker', *receipt['relays'])}
            def open_session(argv):
                name = argv[3]
                role = next((role for role, relay in receipt['relays'].items()
                             if relay['id'] == transport.containers[name]), 'worker')
                rules = history_firewall_rules(receipt['allowlist']) if role == 'worker' else relay_firewall_rules(receipt['relays'][role], receipt['network'])
                stacks = rules.split('*filter')[1:]
                prelude = (
                    'import subprocess,os,json\n'
                    + 'stacks=' + repr(['*filter' + part for part in stacks]) + '\n'
                    + 'def read(command, **kwargs):\n'
                    + '    with open(' + repr(str(logs[role])) + ',"a") as out: out.write(json.dumps([' + repr(role) + ',command[0]])+"\\n")\n'
                    + '    return stacks[command[0]=="ip6tables-save"]\n'
                    + 'subprocess.check_output=read\nos.readlink=lambda path:' + repr(receipt['firewall']['netns'] if role == 'worker' else receipt['relays'][role]['firewall']['netns']) + '\n')
                session = ProbeSession([sys.executable, '-u', '-c', prelude + argv[-1]], startup_timeout=2)
                processes.append(session.process)
                class ObservedSession:
                    def send(self, binding, *, deadline):
                        return session.send(binding, deadline=deadline)
                    def receive(self, *, deadline):
                        result = session.receive(deadline=deadline)
                        transport.stage['data'].add(role)
                        return result
                    def close(self): session.close()
                return ObservedSession()
            transport.open_session = open_session
            watcher.watch(entry, raw, Path(directory) / 'witness.json', rounds=3, interval=.2,
                          transport=transport, clock=clock, on_record=transport.next_round)
            reads = [json.loads(line) for log in logs.values() for line in log.read_text().splitlines()]
            for role in ('worker', *receipt['relays']):
                self.assertEqual(reads.count([role, 'iptables-save']), 3)
                self.assertEqual(reads.count([role, 'ip6tables-save']), 3)
            self.assertTrue(all(process.poll() is not None for process in processes))
            self.assertFalse(transport.containers)


class RelayInspectTests(unittest.TestCase):
    def test_duplicate_missing_and_unexpected_batch_rows_are_rejected(self):
        import history_relay_observer as observer
        _, _, receipt = relay_receipt()
        clock = VirtualClock(); transport = FakeTransport(receipt, clock)
        specs = observer.relay_specs(receipt['relays'])
        def rows(args):
            return transport.run(args).splitlines()
        def duplicate(args):
            values = rows(args)
            return '\n'.join(values + values[:1])
        with self.subTest(fault='duplicate'), self.assertRaisesRegex(ValueError, 'inspect_set_mismatch'):
            observer.inspect_relays(specs, run=duplicate)
        transport.stage = {'before': set(), 'data': set(), 'after': set()}
        with self.subTest(fault='missing'), self.assertRaisesRegex(ValueError, 'inspect_set_mismatch'):
            observer.inspect_relays(specs, run=lambda args: '\n'.join(rows(args)[:-1]))
        transport.stage = {'before': set(), 'data': set(), 'after': set()}
        def unexpected(args):
            values = rows(args)
            row = json.loads(values[-1]); row['name'] = 'unexpected'; values[-1] = json.dumps(row)
            return '\n'.join(values)
        with self.subTest(fault='unexpected'), self.assertRaisesRegex(ValueError, 'inspect_set_mismatch'):
            observer.inspect_relays(specs, run=unexpected)


if __name__ == '__main__': unittest.main()
