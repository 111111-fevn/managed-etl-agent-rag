"""Trusted host observer. The worker itself never receives Docker access."""
import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import time
from evidence_file import atomic_replace
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from app.history_network import LIVE_MAX_AGE_SECONDS, canonical, static_receipt, witness_record
from history_relay_observer import inspect_relays, relay_specs


def docker(args):
    result = subprocess.run(['docker', *args], capture_output=True, text=True,
                            encoding='utf-8', timeout=10)
    if result.returncode:
        raise RuntimeError('history_network_docker_observation_failed')
    return result.stdout


def inspect_worker(receipt, *, run=None):
    run = run or docker
    pinned = receipt['worker']
    # Env values never leave Docker. Only existence of the forbidden key is returned.
    template = ('{"id":{{json .Id}},"name":{{json .Name}},"image":{{json .Image}},'
                '"started_at":{{json .State.StartedAt}},"running":{{json .State.Running}},'
                '"restart_count":{{json .RestartCount}},"privileged":{{json .HostConfig.Privileged}},'
                '"cap_add":{{json .HostConfig.CapAdd}},"cap_drop":{{json .HostConfig.CapDrop}},'
                '"security_opt":{{json .HostConfig.SecurityOpt}},"readonly_rootfs":{{json .HostConfig.ReadonlyRootfs}},'
                '"pid_mode":{{json .HostConfig.PidMode}},"ipc_mode":{{json .HostConfig.IpcMode}},'
                '"network_mode":{{json .HostConfig.NetworkMode}},"devices":{{json .HostConfig.Devices}},'
                '"command":{{json .Config.Cmd}},"mounts":{{json .Mounts}},"tmpfs":{{json .HostConfig.Tmpfs}},'
                '"networks":{{json .NetworkSettings.Networks}},"signing_key_present":"'
                '{{range .Config.Env}}{{if eq (index (split . "=") 0) "EVIDENCE_SIGNING_KEY"}}yes{{end}}{{end}}"}')
    live = json.loads(run(['inspect', '--format', template, pinned['name']]))
    live['name'] = live['name'].lstrip('/')
    live['has_signing_key'] = bool(live.pop('signing_key_present'))
    live['tools_image_id'] = json.loads(run(['image', 'inspect', '--format', '{{json .Id}}', pinned['tools_image_id']]))
    live['mounts'] = sorted([{'destination': m['Destination'], 'source': m['Source'],
                             'rw': m['RW'], 'type': m['Type']} for m in live['mounts']],
                            key=lambda m: m['destination'])
    fields = ('NetworkID', 'EndpointID', 'IPAddress', 'IPPrefixLen', 'Gateway',
              'GlobalIPv6Address', 'GlobalIPv6PrefixLen', 'IPv6Gateway')
    live['networks'] = {name: {key: data[key] for key in fields}
                        for name, data in live['networks'].items()}
    for field in ('cap_add', 'cap_drop', 'security_opt', 'devices'):
        live[field] = live[field] or []
    return live


def inspect_network(name, *, run=None):
    run = run or docker
    template = ('{"name":{{json .Name}},"id":{{json .Id}},"internal":{{json .Internal}},'
                '"ipam":{{json .IPAM.Config}}}')
    return json.loads(run(['network', 'inspect', '--format', template, name]))


# Read every table. Only empty non-filter tables are harmless; all extra rules deny.
# Docker embedded DNS NAT must be removed by the trusted installer before admission.
FIREWALL_SCRIPT = r'''
import hashlib,json,os,re,subprocess

def probe(binding):
    parts = []
    for command in ('iptables-save', 'ip6tables-save'):
        raw = subprocess.check_output([command], text=True, timeout=.75)
        lines = []
        table = None
        for line in raw.splitlines():
            if not line or line.startswith('#'):
                continue
            if line.startswith('*'):
                table = line
            if table != '*filter':
                if line.startswith('-'):
                    raise ValueError('history_network_extra_firewall_rule')
                continue
            lines.append(re.sub(r'\[\d+:\d+\]', '[0:0]', line))
        parts.append('\n'.join(lines) + '\n')
    return {'netns': os.readlink('/proc/self/ns/net'), 'policy': 'history-egress/v1',
            'rules_sha256': hashlib.sha256(''.join(parts).encode()).hexdigest()}
'''


class SystemClock:
    monotonic = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)

    @staticmethod
    def now():
        return datetime.now(timezone.utc)


class DockerTransport:
    """External process adapter; each observation command has the same deadline."""
    def run(self, args, *, deadline=None):
        remaining = 10 if deadline is None else deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('history_network_observation_too_slow')
        result = subprocess.run(['docker', *args], capture_output=True, text=True,
                                encoding='utf-8', timeout=remaining)
        if result.returncode:
            raise RuntimeError('history_network_docker_observation_failed')
        return result.stdout

    def open_session(self, argv):
        from history_probe_session import ProbeSession
        return ProbeSession(argv, startup_timeout=2.)


RELAY_READERS = {}
READERS = {}


class ReaderGroup:
    def __init__(self, receipt, transport):
        self.receipt, self.transport = receipt, transport
        self.names, self.sessions = {}, {}

    def start(self):
        # Record the name before docker run so a timed-out startup is still cleaned.
        targets = {'worker': self.receipt['worker'], **self.receipt.get('relays', {})}
        try:
            for role, target in targets.items():
                name = 'etl-history-witness-' + os.urandom(8).hex()
                self.names[role] = name
                self.transport.run(['run', '-d', '--rm', '--name', name,
                    '--network', 'container:' + target['id'], '--cap-drop', 'ALL',
                    '--cap-add', 'NET_ADMIN', '--security-opt', 'no-new-privileges:true',
                    '--read-only', '--entrypoint', '/venv/bin/python3', self.receipt['worker']['tools_image_id'],
                    '-c', 'import time; time.sleep(86400)'])
            return self
        except BaseException:
            self.close()
            raise

    def warm(self):
        from history_probe_session import CHILD_LOOP
        try:
            for role, name in self.names.items():
                if role not in self.sessions:
                    self.sessions[role] = self.transport.open_session(
                        ['docker', 'exec', '-i', name, '/venv/bin/python3', '-u', '-c', FIREWALL_SCRIPT + CHILD_LOOP])
        except BaseException:
            self.close()
            raise

    def close(self):
        errors = []
        # The shared close has a one-second budget. Run the at-most-five closes
        # together so failed readers cannot multiply that budget serially.
        with ThreadPoolExecutor(max_workers=5) as pool:
            closing = [pool.submit(session.close) for session in self.sessions.values()]
            for future in closing:
                try:
                    future.result()
                except Exception as error:
                    errors.append(error)
        self.sessions.clear()
        if self.names:
            try:
                self.transport.run(['rm', '-f', *self.names.values()], deadline=time.monotonic() + 2.)
            except Exception as error:
                errors.append(error)
        self.names.clear()
        if errors:
            raise RuntimeError('history_network_reader_cleanup_failed') from errors[0]


def start_reader(receipt, *, transport=None):
    group = ReaderGroup(receipt, transport or DockerTransport()).start()
    group.warm()  # READY is startup only: no firewall read until the first challenge.
    name = group.names['worker']
    READERS[name] = group
    RELAY_READERS[name] = {role: name for role, name in group.names.items() if role != 'worker'}
    return name


def stop_reader(name):
    RELAY_READERS.pop(name, None)
    group = READERS.pop(name, None)
    if group is not None:
        group.close()


def observe(receipt, reader, *, deadline=None, receipt_sha256=None):
    group = READERS[reader]
    group.warm()
    deadline = deadline if deadline is not None else time.monotonic() + LIVE_MAX_AGE_SECONDS
    run = lambda args: group.transport.run(args, deadline=deadline)
    specs = relay_specs(receipt['relays']) if 'relays' in receipt else None
    def identities():
        # Parallel only within a phase. Join every before before any challenge;
        # join all data before any after. subprocesses have the shared deadline.
        with ThreadPoolExecutor(max_workers=2) as pool:
            worker_future = pool.submit(inspect_worker, receipt, run=run)
            relay_future = pool.submit(inspect_relays, specs, run=run) if specs is not None else None
            return worker_future.result(), relay_future.result() if relay_future else None
    worker, relays = identities()
    with ThreadPoolExecutor(max_workers=1) as pool:
        network = pool.submit(inspect_network, receipt['network']['name'], run=run)
        for role, session in group.sessions.items():
            session.send({'receipt_sha256': receipt_sha256 or hashlib.sha256(canonical(receipt)).hexdigest(),
                          'namespace': role}, deadline=deadline)
        firewalls = {role: session.receive(deadline=deadline) for role, session in group.sessions.items()}
        live = {'worker': worker, 'network': network.result(), 'firewall': firewalls['worker']}
    after_worker, after_relays = identities()
    if after_worker != worker:
        raise ValueError('history_network_worker_changed_during_observation')
    if after_relays != relays:
        raise ValueError('history_network_relays_changed_during_observation')
    if relays is not None:
        for role, relay in relays.items():
            relay['firewall'] = firewalls[role]
        live['relays'] = relays
    return live


def once(entry, receipt_raw, witness, reader, *, clock=None):
    clock = clock or SystemClock()
    started = clock.now()
    deadline = clock.monotonic() + LIVE_MAX_AGE_SECONDS
    receipt = static_receipt(entry, receipt_raw)
    live = observe(receipt, reader, deadline=deadline, receipt_sha256=hashlib.sha256(receipt_raw).hexdigest())
    record = witness_record(entry, receipt_raw, live, now=started)
    temporary = witness.with_name(witness.name + '.tmp')
    try:
        temporary.write_bytes(canonical(record))
        if clock.monotonic() >= deadline or (clock.now() - started).total_seconds() >= LIVE_MAX_AGE_SECONDS:
            raise ValueError('history_network_observation_too_slow')
        atomic_replace(temporary, witness)
    finally:
        temporary.unlink(missing_ok=True)
    return record


def watch(entry, receipt_raw, witness, *, interval=.5, rounds=None, transport=None,
          clock=None, on_record=None, check_unchanged=None):
    """Publish fresh rounds on a fixed-start cadence; own lock/readers until exit."""
    from history_probe_session import RuntimeWriterLock
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError('history_network_interval_invalid')
    if rounds is not None and (type(rounds) is not int or rounds <= 0):
        raise ValueError('history_network_rounds_invalid')
    clock = clock or SystemClock()
    witness = Path(witness)
    witness.parent.mkdir(parents=True, exist_ok=True)
    with RuntimeWriterLock(witness.with_name(witness.name + '.lock')):
        reader = start_reader(static_receipt(entry, receipt_raw), transport=transport)
        try:
            READERS[reader].warm()
            next_start = clock.monotonic()
            count = 0
            while rounds is None or count < rounds:
                delay = next_start - clock.monotonic()
                if delay > 0:
                    clock.sleep(delay)
                if check_unchanged:
                    check_unchanged()
                record = once(entry, receipt_raw, witness, reader, clock=clock)
                if on_record:
                    on_record(record)
                count += 1
                next_start += interval
                if next_start < clock.monotonic():
                    # Missed slots cannot produce back-to-back stale catch-up work.
                    next_start += (int((clock.monotonic() - next_start) / interval) + 1) * interval
        finally:
            stop_reader(reader)



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipt', type=Path, default=os.environ.get('HISTORY_NETWORK_RECEIPT_FILE'))
    parser.add_argument('--deployment', type=Path, default=os.environ.get('HISTORY_DEPLOYMENT_FILE'))
    parser.add_argument('--resource-id', default=os.environ.get('HISTORY_RESOURCE_ID'))
    parser.add_argument('--witness', type=Path, default=os.environ.get('HISTORY_NETWORK_WITNESS_FILE'))
    parser.add_argument('--interval', type=float, default=0.5)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    if not all((args.receipt, args.deployment, args.resource_id, args.witness)):
        parser.error('receipt, deployment, resource-id and witness are required')
    if not 0.2 <= args.interval < LIVE_MAX_AGE_SECONDS:
        parser.error('interval must be at least 0.2 and below two seconds')
    deployment_raw = args.deployment.read_bytes()
    raw = args.receipt.read_bytes()
    deployment = json.loads(deployment_raw)
    if deployment.get('format') != 'history-worker-deployment/v1':
        parser.error('unsupported history deployment format')
    entry = deployment.get('resources', {}).get(args.resource_id)
    receipt = static_receipt(entry, raw)
    args.witness.parent.mkdir(parents=True, exist_ok=True)
    def check_unchanged():
        if args.deployment.read_bytes() != deployment_raw or args.receipt.read_bytes() != raw:
            raise ValueError('history_network_deployment_changed')
    def published(record):
        print(json.dumps({'schema': record['schema'], 'observed_at': record['observed_at']}), flush=True)
    watch(entry, raw, args.witness, interval=args.interval, rounds=1 if args.once else None,
          check_unchanged=check_unchanged, on_record=published)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())