"""Host-only safe inspect of owned fixed TCP relays and their pinned upstreams."""
import json
import subprocess

def docker(args):
    result = subprocess.run(['docker', *args], capture_output=True, text=True,
                            encoding='utf-8', timeout=10)
    if result.returncode:
        raise RuntimeError('history_network_docker_observation_failed')
    return result.stdout

TEMPLATE = ('{"id":{{json .Id}},"name":{{json .Name}},"image":{{json .Image}},'
    '"started_at":{{json .State.StartedAt}},"running":{{json .State.Running}},'
    '"restart_count":{{json .RestartCount}},"privileged":{{json .HostConfig.Privileged}},'
    '"cap_add":{{json .HostConfig.CapAdd}},"cap_drop":{{json .HostConfig.CapDrop}},'
    '"security_opt":{{json .HostConfig.SecurityOpt}},"readonly_rootfs":{{json .HostConfig.ReadonlyRootfs}},'
    '"pid_mode":{{json .HostConfig.PidMode}},"ipc_mode":{{json .HostConfig.IpcMode}},'
    '"network_mode":{{json .HostConfig.NetworkMode}},"devices":{{json .HostConfig.Devices}},'
    '"command":{{json .Config.Cmd}},"entrypoint":{{json .Config.Entrypoint}},'
    '"user":{{json .Config.User}},"mounts":{{json .Mounts}},"ports":{{json .HostConfig.PortBindings}},'
    '"networks":{{json .NetworkSettings.Networks}},"forbidden_env":"'
    '{{range .Config.Env}}{{if or (eq (index (split . "=") 0) "EVIDENCE_SIGNING_KEY") (eq (index (split . "=") 0) "SECRET_KEY") '
    '(eq (index (split . "=") 0) "PASSWORD") (eq (index (split . "=") 0) "TOKEN") (eq (index (split . "=") 0) "API_KEY")}}yes{{end}}{{end}}"}')


def inspect_relays(specs, *, run=None):
    names = list(dict.fromkeys(value[key] for value in specs.values()
                               for key in ('name', 'upstream_container')))
    rows = [json.loads(line) for line in (run or docker)(['inspect', '--format', TEMPLATE, *names]).splitlines()]
    observed = [row['name'].lstrip('/') for row in rows]
    if len(observed) != len(names) or len(set(observed)) != len(observed) or set(observed) != set(names):
        raise ValueError('history_network_relay_inspect_set_mismatch')
    by_name = dict(zip(observed, rows))
    result = {}
    fields = ('NetworkID', 'EndpointID', 'IPAddress', 'IPPrefixLen', 'Gateway',
              'GlobalIPv6Address', 'GlobalIPv6PrefixLen', 'IPv6Gateway')
    for role, spec in specs.items():
        row = by_name[spec['name']]
        row['name'] = row['name'].lstrip('/')
        if spec.get('image_id') and row['image'] != spec['image_id']:
            raise ValueError('history_network_relay_image_drift')
        row['forbidden_env'] = bool(row['forbidden_env'])
        row['networks'] = {name: {key: value[key] for key in fields}
                           for name, value in row['networks'].items()}
        for key in ('cap_add', 'cap_drop', 'security_opt', 'devices', 'mounts'):
            row[key] = row[key] or []
        row['ports'] = row['ports'] or {}
        upstream = by_name[spec['upstream_container']]
        row['upstream'] = {key: upstream[key] for key in ('id', 'image', 'started_at', 'running', 'restart_count')}
        row['upstream']['name'] = spec['upstream_container']
        row['upstream']['networks'] = {name: {key: value[key] for key in fields}
                                      for name, value in upstream['networks'].items()}
        row['upstream_endpoint'] = spec['upstream_endpoint']
        result[role] = row
    return result


def relay_specs(relays):
    return {role: {'name': row['name'], 'upstream_container': row.get('upstream_container') or row['upstream']['name'],
                   'upstream_endpoint': row['upstream_endpoint'], 'image_id': row.get('image_id') or row.get('image')}
            for role, row in relays.items()}
