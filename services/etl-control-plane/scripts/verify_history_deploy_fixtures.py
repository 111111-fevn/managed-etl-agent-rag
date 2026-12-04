"""Exercise create's local-image build boundary without Docker or credentials."""
import json
import tempfile
from pathlib import Path
from unittest.mock import patch
import deploy_history_worker as deploy

BASE = 'sha256:' + 'a' * 64
TOOLS = 'sha256:' + 'b' * 64


def image_metadata(image_id, *, role=None, counterfeit=None):
    base_id = TOOLS if role == 'relay' or image_id == TOOLS else BASE
    config = {'Env': ['PATH=/usr/bin', 'APP_MODE=fixed'], 'WorkingDir': '/app',
              'Labels': {'approved': 'yes'}, 'User': '', 'Entrypoint': ['base'], 'Cmd': ['base-cmd']}
    layers = ['sha256:tools-layer'] if base_id == TOOLS else ['sha256:worker-layer']
    if role:
        layers += ['sha256:owned-' + role + '-1', 'sha256:owned-' + role + '-2']
        config.update({'User': 'relay', 'Cmd': None} if role == 'relay' else {})
        config['Entrypoint'] = ['python', '/opt/history/' + ('history_tcp_relay.py' if role == 'relay' else 'entry.py')]
        if role == 'worker': config['Cmd'] = ['celery', '-A', 'app.celery_app:celery', 'worker', '-Q',
                                            'managed_history', '--concurrency=1', '--pool=solo', '--loglevel=INFO']
        if counterfeit == role + '-layers': layers[0] = 'sha256:unapproved-layer'
        if counterfeit == role + '-config': config['Env'] = ['PATH=/attacker']
        if counterfeit == role + '-derived-base': layers.insert(1, 'sha256:malicious-derived-B')
    return {'Id': image_id, 'RepoTags': ['fixture-tools:local' if base_id == TOOLS else 'fixture-base:local'],
            'RepoDigests': [], 'Os': 'linux', 'Architecture': 'amd64',
            'RootFS': {'Type': 'layers', 'Layers': layers}, 'Config': config}



def history_metadata(role=None, counterfeit=None):
    base = [{'CreatedBy': 'approved base command', 'Size': '100', 'Comment': 'buildkit.dockerfile.v0'}]
    if role is None: return base
    commands = (['CMD ' + json.dumps(deploy.WORKER_COMMAND), 'ENTRYPOINT ["python", "/opt/history/entry.py"]',
        'COPY entry.py /opt/history/entry.py # buildkit', 'COPY app /app/app # buildkit'] if role == 'worker' else
        ['ENTRYPOINT ["python", "/opt/history/history_tcp_relay.py"]', 'USER relay',
         'COPY history_tcp_relay.py /opt/history/history_tcp_relay.py # buildkit',
         'RUN /bin/sh -c adduser --disabled-' + 'pass' + 'word --gecos "" relay # buildkit'])
    suffix = [{'CreatedBy': command, 'Size': '0' if command.startswith(('CMD ', 'ENTRYPOINT ', 'USER ')) else '1',
               'Comment': 'buildkit.dockerfile.v0'} for command in commands]
    if counterfeit == role + '-history-boundary': base[0]['CreatedBy'] = 'unapproved different ancestor'
    if counterfeit == role + '-history-suffix': suffix[-1]['CreatedBy'] = 'RUN /bin/sh -c evil'
    if counterfeit == role + '-derived-history': suffix.append({'CreatedBy': 'ENV ONBUILD=malicious', 'Size': '0', 'Comment': ''})
    return suffix + base

def check(drift=None, counterfeit=None, use_digest=False, *,
          base_tags=('fixture-base:local',), tools_tag='fixture-tools:local', expected_error=None):
    base_tag = next((tag for tag in base_tags or () if tag), '')
    with tempfile.TemporaryDirectory() as directory:
        runtime = Path(directory) / 'real-network-fixture'
        runtime.mkdir()
        environment = runtime / 'environment.json'
        environment.write_text(json.dumps({'format': 'issue23-managed-l2-environment/v1'}))
        (runtime / 'history-schema-request.json').write_text(json.dumps({
            'schema': 'fixture_schema', 'command_public_key': 'fixture_public_key'}))
        builds = []
        calls = []
        tag_reads = {'worker': 0, 'relay': 0}

        def tag_id(role):
            tag_reads[role] += 1
            threshold = 2 if drift == role + '-before' else 3
            changed = drift in (role + '-before', role + '-after') and tag_reads[role] >= threshold
            return json.dumps('sha256:' + 'c' * 64 if changed else BASE if role == 'worker' else TOOLS)

        def docker(args):
            calls.append(args)
            if args[:2] == ['image', 'history']:
                role = 'worker' if args[-1] == 'sha256:' + 'd' * 64 else 'relay' if args[-1] == 'sha256:' + 'e' * 64 else None
                return '\n'.join(json.dumps(row) for row in history_metadata(role, counterfeit))
            if args[:2] == ['image', 'inspect']:
                if args[3] == '{{json .}}':
                    role = 'worker' if args[-1] == 'sha256:' + 'd' * 64 else 'relay' if args[-1] == 'sha256:' + 'e' * 64 else None
                    image_id = TOOLS if args[-1] == 'fixture-tools:local' else BASE if args[-1] == 'fixture-base:local' else args[-1]
                    metadata = image_metadata(image_id, role=role, counterfeit=counterfeit)
                    if role and counterfeit == role + '-image-id': metadata['Id'] = 'sha256:' + 'f' * 64
                    if role and counterfeit == role + '-platform': metadata['Architecture'] = 'arm64'
                    if use_digest and role is None:
                        metadata['RepoDigests'] = ['fixture-base@' + image_id]
                    return json.dumps(metadata)
                assert '@' not in args[-1], 'RepoDigests must not be inspected or used as FROM'
                if args[-1] == BASE and args[3] == '{{json .RepoTags}}':
                    return json.dumps(base_tags)
                if args[-1] == base_tag:
                    return tag_id('worker')
                if args[-1] == tools_tag:
                    return tag_id('relay')
                return json.dumps('sha256:' + 'd' * 64)
            if args[0] == 'inspect':
                host = '172.19.0.5' if args[-1] == 'etl-connector-doris' else '172.19.0.2'
                return json.dumps({'running': True, 'networks': {
                    'etl-agent_default': {'IPAddress': host, 'NetworkID': 'default-id', 'EndpointID': 'default-endpoint'},
                    'etl-connectors': {'IPAddress': '172.20.0.10', 'NetworkID': 'connector-id', 'EndpointID': 'connector-endpoint'}}})
            if args[0] == 'ps':
                return ''
            if args[0] == 'build':
                assert '--pull=false' in args, 'each local build must disable pulling'
                dockerfile = Path(args[args.index('-f') + 1]).read_text()
                expected = base_tag if len(builds) == 0 else tools_tag
                assert dockerfile.startswith('FROM ' + expected + '\n')
                builds.append(dockerfile)
                return 'sha256:' + ('d' if len(builds) == 1 else 'e') * 64
            if args[:2] == ['network', 'create']:
                raise RuntimeError('fixture_stop_before_network_mutation')
            raise AssertionError(args)

        argv = ['deploy_history_worker.py', 'create', '--environment', str(environment),
                '--tools-image=' + tools_tag, '--base-image', BASE]
        with patch.object(deploy, 'docker', docker), patch('sys.argv', argv):
            try:
                deploy.main()
            except (RuntimeError, ValueError) as exc:
                expected = ('tools_image_id_changed' if drift.startswith('relay') else 'approved_base_image_id_changed') if drift else 'build_base_provenance_mismatch' if counterfeit else 'fixture_stop_before_network_mutation'
                expected = expected_error or expected
                assert str(exc) == expected, (str(exc), expected)
            else:
                raise AssertionError('expected deterministic stop')
        expected_builds = 0 if expected_error else {'worker-before': 0, 'relay-before': 1}.get(drift, 1 if counterfeit and counterfeit.startswith('worker') else 2)
        assert len(builds) == expected_builds, (drift, len(builds), expected_builds)
        statefile = runtime / 'history-owned' / 'state.json'
        if statefile.exists():
            state = json.loads(statefile.read_bytes())
            assert state['created'] == []
        assert not any(args[0] == 'run' for args in calls)
        if drift or counterfeit or expected_error:
            assert not any(args[0] == 'network' for args in calls)
        if counterfeit and '-derived-' in counterfeit:
            assert any(args[-1] == 'fixture-base:local' for args in calls if args[0] == 'image')


def check_witness_refresh():
    from datetime import timedelta
    import watch_real_network_witness as watcher
    from verify_real_network_witness_fixtures import RECEIPT, LIVE, NOW
    from app.real_network import read_witness
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        witness, copy = root / 'witness.json', root / 'control' / 'parent-witness.json'
        copy.parent.mkdir()
        with patch.object(watcher, 'observe_containers', return_value=LIVE):
            watcher.observe_once(RECEIPT, witness, root / 'anchor', now=NOW, witness_copies=[copy])
            first = copy.read_bytes()
            # The trusted observer replaces files; the directory mount must see the new inode.
            watcher.observe_once(RECEIPT, witness, root / 'anchor', now=NOW + timedelta(seconds=1),
                                 witness_copies=[copy])
        assert copy.read_bytes() != first
        assert copy.read_bytes() == witness.read_bytes()
        assert read_witness(str(copy), RECEIPT, NOW + timedelta(seconds=2))
        try:
            read_witness(str(copy), RECEIPT, NOW + timedelta(seconds=4))
        except ValueError as error:
            assert str(error) == 'network_witness_stale'
        else:
            raise AssertionError('stopped observer must not leave a qualified copy')


def check_worker_start(phase='create', parent_state='fresh', upstream_state='valid'):
    from datetime import datetime, timezone, timedelta
    from verify_real_network_witness_fixtures import RECEIPT, LIVE, ANCHOR
    from app.real_network import canonical, witness_record
    with tempfile.TemporaryDirectory() as directory:
        runtime = Path(directory) / 'real-network-start'
        runtime.mkdir()
        environment = runtime / 'environment.json'
        environment.write_text(json.dumps({'format': 'issue23-managed-l2-environment/v1',
            'application': {'SECRET_MASTER_KEY': 'fixture-only'},
            'target': {'backend_route': {'backend_id': 1}}}))
        (runtime / 'history-schema-request.json').write_text(json.dumps({
            'schema': 'fixture_schema', 'command_public_key': 'fixture_public_key',
            'database_url': 'postgresql://user:fixture@127.0.0.1/db',
            'redis_url': 'redis://127.0.0.1:6379/0'}))
        (runtime / 'resources.json').write_text(json.dumps({'l2-target': {
            'physical_cluster_id': 'fixture-cluster', 'database': 'fixture',
            'execution_writer': {'username': 'writer'}}}))
        (runtime / 'manifest.json').write_text(json.dumps({'resources': {}}))
        (runtime / 'network-receipt.json').write_bytes(canonical(RECEIPT))
        observed = datetime.now(timezone.utc) - timedelta(seconds=10 if parent_state == 'stale' else 0)
        if parent_state != 'missing':
            (runtime / 'witness.json').write_bytes(canonical(witness_record(RECEIPT, LIVE, ANCHOR, observed)))
        owned = runtime / 'history-owned'
        control = owned / 'control'
        if phase == 'attest':
            control.mkdir(parents=True)
            (owned / 'state.json').write_text(json.dumps({'worker': 'fixture-worker', 'schema': 'fixture_schema'}))
        calls = []
        def docker(args):
            calls.append(args)
            if args[:2] == ['image', 'history']:
                role = 'worker' if args[-1] == 'sha256:' + 'd' * 64 else 'relay' if args[-1] == 'sha256:' + 'e' * 64 else None
                return '\n'.join(json.dumps(row) for row in history_metadata(role))
            if args[:2] == ['image', 'inspect']:
                if args[3] == '{{json .}}':
                    role = 'worker' if args[-1] == 'sha256:' + 'd' * 64 else 'relay' if args[-1] == 'sha256:' + 'e' * 64 else None
                    return json.dumps(image_metadata(args[-1], role=role))
                if args[-1] == BASE and args[3] == '{{json .RepoTags}}':
                    return json.dumps(['fixture-base:local'])
                if args[-1] == 'fixture-base:local': return json.dumps(BASE)
                if args[-1] == 'fixture-tools:local': return json.dumps(TOOLS)
                return json.dumps('sha256:' + 'd' * 64)
            if args[0] == 'inspect':
                assert '.Config.Env' not in ' '.join(args)
                host = '172.19.0.5' if args[-1] == 'etl-connector-doris' else '172.19.0.2' if args[-1] == 'etl-agent-postgres-1' else '172.19.0.3'
                endpoint = {'IPAddress': host, 'NetworkID': 'default-id', 'EndpointID': 'default-endpoint'}
                if upstream_state == 'empty-id': endpoint['NetworkID'] = ''
                if upstream_state == 'empty-endpoint': endpoint['EndpointID'] = ''
                if upstream_state in ('public', 'loopback', 'metadata', 'invalid', 'ipv6'):
                    endpoint['IPAddress'] = {'public': '8.8.8.8', 'loopback': '127.0.0.1',
                        'metadata': '169.254.169.254', 'invalid': '', 'ipv6': 'fd00::1'}[upstream_state]
                return json.dumps({'running': upstream_state != 'stopped', 'networks': {
                    'etl-agent_default': endpoint,
                    'etl-connectors': {'IPAddress': '172.20.0.10', 'NetworkID': 'connector-id', 'EndpointID': 'connector-endpoint'}}})
            if args[0] == 'ps': return ''
            if args[0] == 'build':
                return 'sha256:' + ('d' if str(args[args.index('-f') + 1]).endswith('.worker') else 'e') * 64
            if args[:2] == ['network', 'create']: return 'fixture-network'
            if args[:2] == ['network', 'connect']: return ''
            if args[0] == 'run':
                if 'etl-history-start-worker' in args:
                    assert (control / 'parent-witness.json').exists(), 'worker missing parent witness at start'
                    assert (control / 'parent-witness.json').read_bytes() == (runtime / 'witness.json').read_bytes()
                    mount = args[args.index('--mount') + 1]
                    assert 'src=' + str(control.resolve()) + ',dst=/run/control,readonly' == mount.removeprefix('type=bind,')
                    assert str(runtime.resolve()) + ',dst=' not in mount
                    env = (owned / 'worker.env').read_text()
                    assert 'REAL_NETWORK_LIVE_WITNESS_FILE=/run/control/parent-witness.json' in env
                    assert 'EVIDENCE_SIGNING_KEY' not in env
                return 'fixture-container'
            raise AssertionError(args)
        def prepare(args):
            assert (control / 'parent-witness.json').exists(), 'attest missing parent witness'
            (runtime / 'history-network-receipt.json').write_text(json.dumps({'relays': {}}))
            for name in ('history-deployment.json', 'history-witness.json'):
                (runtime / name).write_text('{}')
        argv = ['deploy_history_worker.py', phase, '--environment', str(environment),
                '--tools-image', 'fixture-tools:local', '--base-image', BASE]
        with patch.object(deploy, 'docker', docker), patch.object(deploy, 'prepare', prepare),              patch.object(deploy, 'inspect_network', return_value={'ipam': [{'Subnet': '10.222.0.0/24'}]}),              patch('sys.argv', argv):
            try:
                deploy.main()
            except ValueError as error:
                expected = 'approved_upstream_endpoint_invalid' if upstream_state != 'valid' else 'network_witness_unreadable' if parent_state == 'missing' else 'network_witness_stale'
                assert str(error) == expected, (str(error), expected)
                assert not any(c[0] == 'run' and 'etl-history-start-worker' in c for c in calls)
                if upstream_state != 'valid': assert not any(c[0] in ('build', 'run', 'network') for c in calls)
                return
            assert parent_state == 'fresh' and upstream_state == 'valid', 'invalid input accepted'
        assert (control / 'parent-witness.json').exists()
        if phase == 'create':
            assert len([c for c in calls if c[0] == 'run']) == 5
            deployment = json.loads((runtime / 'history-deployment.json').read_bytes())
            assert deployment['relays']['doris_sql']['upstream_endpoint'] == {'host': '172.19.0.5', 'port': 9030}
            state = json.loads((owned / 'state.json').read_bytes())
            assert set(state['build_provenance']) == {'worker', 'relay'}
            assert state['build_provenance']['relay']['base_image_id'] == TOOLS
        else: assert not any(c[0] in ('run', 'build') for c in calls)


def check_watcher_parent_failures():
    import hashlib
    import watch_history_worker as watcher
    cases = ('missing-receipt', 'missing-manifest', 'malformed-manifest',
             'missing-resource', 'malformed-receipt')
    for case in cases:
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            control = runtime / 'history-owned' / 'control'
            control.mkdir(parents=True)
            (control.parent / 'state.json').write_text('{}')
            environment = runtime / 'environment.json'
            environment.write_text('{}')
            (runtime / 'history-deployment.json').write_text(json.dumps({'resources': {'l2-target': {}}}))
            (runtime / 'history-network-receipt.json').write_bytes(b'{}')
            raw = b'{'
            if case != 'missing-receipt':
                (runtime / 'network-receipt.json').write_bytes(raw)
            if case != 'missing-manifest':
                manifest = {'resources': {'l2-target': {'network_receipt_sha256': hashlib.sha256(raw).hexdigest()}}}
                if case == 'missing-resource': manifest['resources'] = {}
                (runtime / 'manifest.json').write_text('{' if case == 'malformed-manifest' else json.dumps(manifest))
            (runtime / 'witness.json').write_text('{}')
            reader = object()
            argv = ['watch_history_worker.py', '--environment', str(environment)]
            with patch('sys.argv', argv), patch.dict(watcher.os.environ), \
                    patch.object(watcher, 'static_receipt', return_value={}), \
                    patch.object(watcher, 'start_reader', return_value=reader) as start, \
                    patch.object(watcher, 'stop_reader') as stop:
                try:
                    watcher.main()
                except (OSError, ValueError, KeyError) as error:
                    if case == 'malformed-receipt':
                        assert str(error) == 'network_receipt_unparsable'
                    elif case.startswith('missing-') and case != 'missing-resource':
                        assert isinstance(error, FileNotFoundError)
                    elif case == 'malformed-manifest':
                        assert isinstance(error, json.JSONDecodeError)
                    else:
                        assert isinstance(error, KeyError)
                else:
                    raise AssertionError('invalid parent admitted: ' + case)
                if case == 'malformed-receipt':
                    start.assert_called_once()
                    stop.assert_called_once_with(reader)
                else:
                    start.assert_not_called()
                    stop.assert_not_called()
            assert not (control / 'armed').exists()
            assert not (runtime / 'history-worker-ready.json').exists()
    print('PASS watcher parent initialization failures never leak reader; five offline cases')


def main():
    check_watcher_parent_failures()
    for role in ('worker', 'relay'):
        for mismatch in ('image-id', 'platform', 'layers', 'config', 'derived-base', 'history-boundary',
                         'history-suffix', 'derived-history'):
            check(counterfeit=role + '-' + mismatch)
    check_worker_start()
    check_worker_start('attest')
    for phase in ('create', 'attest'):
        for parent in ('missing', 'stale'):
            check_worker_start(phase, parent_state=parent)
    for upstream in ('empty-id', 'empty-endpoint', 'stopped', 'public', 'loopback', 'metadata', 'invalid', 'ipv6'):
        check_worker_start(upstream_state=upstream)
    check_witness_refresh()
    check()
    for role in ('worker', 'relay'):
        for timing in ('before', 'after'):
            check(drift=role + '-' + timing)
    check(use_digest=True)
    for absent in (None, []):
        check(base_tags=absent, expected_error='approved_base_image_has_no_local_tag')
    for invalid in ('', BASE, 'fixture@' + BASE, 'fixture', 'registry:5000/name',
                    'fixture:bad tag', 'fixture:local\nRUN evil', 'fixture:local\n',
                    ' fixture:local', 'fixture:local\t', 'Fixture:local', '-fixture:local', 'fixture:'):
        check(base_tags=[invalid], expected_error='approved_base_image_tag_required')
        check(tools_tag=invalid, expected_error='tools_image_tag_required')
    check(base_tags=['', 'registry.example:5000/team/base:approved'],
          tools_tag='localhost:5001/team/tools:approved', use_digest=True)
    compact = '{"resources":{"中文":1},"format":"fixture"}'
    pretty = json.dumps(json.loads(compact), indent=2, ensure_ascii=False)
    assert deploy.digest(json.loads(compact)) == deploy.digest(json.loads(pretty))
    print('PASS worker start/attest parent witness, atomic refresh/staleness, layer+Config provenance, live upstream endpoint and invalid address denies; docker_called=false; real_l2_claim=false')


if __name__ == '__main__':
    with patch('subprocess.run', side_effect=AssertionError('offline_fixture_forbids_subprocess')):
        main()
