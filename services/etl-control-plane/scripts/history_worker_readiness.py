"""Trusted host read-only readiness probe; never dispatches a task or prints credentials."""
import argparse
import hashlib
import json
import re
import subprocess
import time
from evidence_file import atomic_replace
from datetime import datetime, timezone
from pathlib import Path

from history_probe_session import ProbeSession, RuntimeWriterLock, CHILD_LOOP


# Select safe inspect fields explicitly; never capture Docker Config.Env.
_INSPECT = '[{"Id":{{json .Id}},"Name":{{json .Name}},"Image":{{json .Image}},"RestartCount":{{json .RestartCount}},"State":{"Running":{{json .State.Running}},"Pid":{{json .State.Pid}},"StartedAt":{{json .State.StartedAt}}},"Hostname":{{json .Config.Hostname}}}]'
_PROBE = """
import hashlib,json,os,socket
from sqlalchemy import text
from app.db import Session
from app.celery_app import celery
with Session() as db:
    db.execute(text('SET TRANSACTION READ ONLY'))
    db.execute(text('SET LOCAL statement_timeout = 1000'))
    schema=db.scalar(text('SELECT current_schema()'))
node='celery@'+socket.gethostname()
reply=celery.control.inspect(destination=[node],timeout=1).active_queues()
if not isinstance(reply,dict) or set(reply)!={node} or not isinstance(reply[node],list):
    raise RuntimeError('history_consumer_unavailable')
queues=[q['name'] for q in reply[node]]
print(json.dumps({'schema':schema,'command_public_key_sha256':hashlib.sha256(os.environ.get('COMMAND_PUBLIC_KEY','').encode()).hexdigest(),'node':node,'queues':queues}))
"""


def _identity(value):
    return {'id': value['Id'], 'name': value['Name'].removeprefix('/'),
            'image': value['Image'], 'started_at': value['State']['StartedAt'],
            'restart_count': value['RestartCount']}


def probe_history_worker(receipt_raw, *, expected_schema, expected_public_key_sha256, runner=None, session=None, deadline=None, observed_at=None):
    """Inspect exact receipt worker before/after its read-only PG and queue probe."""
    runner = runner or subprocess.run
    try:
        worker = json.loads(receipt_raw)['worker']
        expected = {key: worker[key] for key in ('id', 'name', 'image', 'started_at', 'restart_count')}
        if not re.fullmatch('[0-9a-f]{64}', worker['id']) or not expected_schema or not re.fullmatch('[0-9a-f]{64}', expected_public_key_sha256):
            raise ValueError('invalid binding')
    except (KeyError, TypeError, ValueError):
        raise ValueError('history_worker_readiness_binding_invalid') from None

    deadline = deadline or time.monotonic() + 2

    def execute(argv):
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError('deadline')
            result = runner(argv, capture_output=True, text=True, timeout=remaining, check=False)
            if result.returncode != 0 or len(result.stdout) > 65536:
                raise ValueError('process failed')
            return json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            raise ValueError('history_worker_readiness_probe_unavailable') from None

    observed_at = observed_at or datetime.now(timezone.utc)
    before = execute(['docker', 'inspect', '--format', _INSPECT, worker['id']])
    def exact(observed):
        try:
            value = observed[0]
            if len(observed) != 1 or _identity(value) != expected or value['State']['Running'] is not True or not value['Hostname'] or type(value['State']['Pid']) is not int or value['State']['Pid'] <= 0:
                raise ValueError('identity')
            return value
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise ValueError('history_worker_readiness_identity_changed') from None
    initial = exact(before)
    if session is None:
        report = execute(['docker', 'exec', worker['id'], 'python', '-c', _PROBE])
    else:
        report = session.request({'receipt_sha256': hashlib.sha256(receipt_raw).hexdigest(),
                                  'worker': expected, 'schema': expected_schema,
                                  'command_public_key_sha256': expected_public_key_sha256}, deadline=deadline)
    after = exact(execute(['docker', 'inspect', '--format', _INSPECT, worker['id']]))
    if (after['Hostname'] != initial['Hostname'] or after['State']['Pid'] != initial['State']['Pid'] or time.monotonic() > deadline
            or (datetime.now(timezone.utc) - observed_at).total_seconds() > 2):
        raise ValueError('history_worker_readiness_identity_changed')
    if (not isinstance(report, dict) or set(report) != {'schema', 'command_public_key_sha256', 'node', 'queues'}
            or report['schema'] != expected_schema or report['command_public_key_sha256'] != expected_public_key_sha256
            or report['node'] != 'celery@' + initial['Hostname'] or report['queues'] != ['managed_history']):
        raise ValueError('history_worker_readiness_probe_mismatch')
    return {'format': 'history-worker-ready/v1', **report, 'worker': expected,
            'history_network_receipt_sha256': hashlib.sha256(receipt_raw).hexdigest(),
            'observed_at': observed_at.isoformat()}


def _binding(runtime):
    names = ('history-schema-request.json', 'history-network-receipt.json', 'history-worker-armed.json')
    snapshot = {name: (runtime / name).read_bytes() for name in names}
    request = json.loads(snapshot[names[0]])
    raw = snapshot[names[1]]
    armed = json.loads(snapshot[names[2]])
    key_hash = hashlib.sha256(request['command_public_key'].encode()).hexdigest()
    worker = json.loads(raw)['worker']
    if (armed.get('worker') != worker['name'] or armed.get('worker_image') != worker['image']
            or armed.get('format') != 'history-worker-armed/v1' or armed.get('schema') != request['schema']
            or armed.get('command_public_key_sha256') != key_hash
            or armed.get('history_network_receipt_sha256') != hashlib.sha256(raw).hexdigest()):
        raise ValueError('history_worker_readiness_armed_mismatch')
    return snapshot, request, raw, key_hash


def _unchanged(runtime, snapshot):
    return all((runtime / name).read_bytes() == raw for name, raw in snapshot.items())


def _refresh(runtime, *, runner=None, session=None, snapshot=None):
    started = time.monotonic()
    observed_at = datetime.now(timezone.utc)
    destination = runtime / 'history-worker-ready.json'
    temporary = destination.with_suffix('.json.tmp')
    deadline = started + 2
    try:
        current, request, raw, key_hash = _binding(runtime)
        if snapshot is not None and current != snapshot:
            raise ValueError('binding changed')
        options = {'runner': runner, 'deadline': deadline, 'observed_at': observed_at}
        if session is not None:
            options.update(session=session, deadline=deadline)
        ready = probe_history_worker(raw, expected_schema=request['schema'],
                                     expected_public_key_sha256=key_hash, **options)
        if not _unchanged(runtime, current) or time.monotonic() > deadline:
            raise ValueError('binding changed or deadline')
        temporary.write_text(json.dumps(ready), encoding='utf-8')
        if not _unchanged(runtime, current) or time.monotonic() > deadline:
            raise ValueError('binding changed or deadline')
        atomic_replace(temporary, destination)
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(ready['observed_at'])).total_seconds()
        if not _unchanged(runtime, current) or time.monotonic() > deadline or not 0 <= age <= 2:
            raise ValueError('binding changed or deadline')
        return ready
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        destination.unlink(missing_ok=True)
        raise ValueError('history_worker_readiness_not_ready') from None
    finally:
        temporary.unlink(missing_ok=True)


def refresh_worker_ready(runtime, *, runner=None):
    """One-shot writer; production watch owns one lock and a persistent stream."""
    runtime = Path(runtime)
    with RuntimeWriterLock(runtime / 'history-worker-ready.lock'):
        return _refresh(runtime, runner=runner)


# Imports are warmed once, with stdout redirected so it remains protocol-only.
# No artifact path or Docker socket is passed to this in-container child.
_STREAM_PROBE = """
import contextlib,os
with open(os.devnull,'w') as silent, contextlib.redirect_stdout(silent):
    import hashlib,socket
    from sqlalchemy import text
    from app.db import Session
    from app.celery_app import celery

def probe(binding):
    with Session() as db:
        db.execute(text('SET TRANSACTION READ ONLY'))
        db.execute(text('SET LOCAL statement_timeout = 1000'))
        schema=db.scalar(text('SELECT current_schema()'))
    node='celery@'+socket.gethostname()
    reply=celery.control.inspect(destination=[node],timeout=1).active_queues()
    if not isinstance(reply,dict) or set(reply)!={node} or not isinstance(reply[node],list):
        raise RuntimeError('history_consumer_unavailable')
    queues=[q['name'] for q in reply[node]]
    return {'schema':schema,'command_public_key_sha256':hashlib.sha256(os.environ.get('COMMAND_PUBLIC_KEY','').encode()).hexdigest(),'node':node,'queues':queues}
""" + CHILD_LOOP


class ReadinessStream:
    """Exclusive writer owning a warmed read-only child and immutable binding."""
    def __init__(self, runtime, *, runner=None, session_factory=None):
        self.runtime = Path(runtime)
        self.runner = runner
        self.session_factory = session_factory or ProbeSession
        self.session = None
        self.snapshot = None
        self.lock = RuntimeWriterLock(self.runtime / 'history-worker-ready.lock')

    def __enter__(self):
        self.lock.__enter__()
        try:
            self.warm()
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def warm(self):
        self.close()
        (self.runtime / 'history-worker-ready.json').unlink(missing_ok=True)
        try:
            self.snapshot, _, raw, _ = _binding(self.runtime)
            worker = json.loads(raw)['worker']
            if not re.fullmatch('[0-9a-f]{64}', worker['id']):
                raise ValueError('identity')
            self.session = self.session_factory(['docker', 'exec', '-i', worker['id'], 'python', '-u', '-c', _STREAM_PROBE])
            if not _unchanged(self.runtime, self.snapshot):
                raise ValueError('binding changed')
        except (OSError, ValueError, KeyError, TypeError):
            self.close()
            (self.runtime / 'history-worker-ready.json').unlink(missing_ok=True)
            raise ValueError('history_worker_readiness_not_ready') from None

    def refresh(self):
        try:
            if self.session is None:
                raise ValueError('session closed')
            return _refresh(self.runtime, runner=self.runner, session=self.session, snapshot=self.snapshot)
        except BaseException:
            self.close()
            (self.runtime / 'history-worker-ready.json').unlink(missing_ok=True)
            raise

    def close(self):
        if self.session:
            self.session.close()
            self.session = None

    def __exit__(self, *args):
        try:
            self.close()
        finally:
            try:
                (self.runtime / 'history-worker-ready.json').unlink(missing_ok=True)
            finally:
                self.lock.__exit__(*args)


def validate_worker_ready(runtime, handshake, *, now=None):
    """Container consumer of host-owned artifact; current receipt identity and 2s TTL required."""
    runtime = Path(runtime)
    try:
        raw = (runtime / 'history-network-receipt.json').read_bytes()
        worker = json.loads(raw)['worker']
        ready = json.loads((runtime / 'history-worker-ready.json').read_bytes())
        observed = datetime.fromisoformat(ready['observed_at'])
        age = ((now or datetime.now(timezone.utc)) - observed).total_seconds()
        expected = {key: worker[key] for key in ('id', 'name', 'image', 'started_at', 'restart_count')}
        if (ready.get('format') != 'history-worker-ready/v1' or ready.get('worker') != expected
                or ready.get('schema') != handshake['schema']
                or ready.get('command_public_key_sha256') != hashlib.sha256(handshake['command_public_key'].encode()).hexdigest()
                or ready.get('history_network_receipt_sha256') != hashlib.sha256(raw).hexdigest()
                or ready.get('queues') != ['managed_history'] or not isinstance(ready.get('node'), str)
                or not ready['node'].startswith('celery@') or not 0 <= age <= 2):
            raise ValueError('mismatch')
        return ready
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ValueError('history_worker_ready_invalid_or_stale') from None


def watch_readiness(stream, *, clock=time.monotonic, sleep=time.sleep):
    """Half-second start grid; skip missed slots instead of catch-up runs."""
    origin = clock()
    tick = 0
    while True:
        target = origin + tick * .5
        delay = target - clock()
        if delay > 0:
            sleep(delay)
        try:
            if stream.session is None:
                stream.warm()
            stream.refresh()
            print(json.dumps({'history_worker_ready': True}), flush=True)
        except ValueError:
            pass
        tick = max(tick + 1, int((clock() - origin) / .5) + 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--once', action='store_true')
    mode.add_argument('--watch', action='store_true')
    args = parser.parse_args()
    try:
        if args.once:
            refresh_worker_ready(args.runtime)
            print(json.dumps({'history_worker_ready': True}), flush=True)
        else:
            with ReadinessStream(args.runtime) as stream:
                watch_readiness(stream)
    except ValueError:
        raise SystemExit('history_worker_readiness_not_ready') from None


if __name__ == '__main__':
    main()
