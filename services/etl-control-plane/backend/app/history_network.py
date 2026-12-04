"""Dedicated history-worker network gate; workers read evidence, never Docker.

A trusted host binds one original worker/container/netns to a narrow TCP allowlist.
The receipt pins immutable deployment facts; the witness must repeat all facts
within two seconds. This is separate from the engine/gateway/source protocol.
"""
import hashlib
import ipaddress
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

RECEIPT_SCHEMA = 'history-network-receipt/v1'
WITNESS_SCHEMA = 'history-network-witness/v1'
LIVE_MAX_AGE_SECONDS = 2
_BINDING = {'resource_fingerprint', 'writer_resource_fingerprint', 'physical_cluster_id',
            'database', 'backend_route', 'sql_route', 'worker_role', 'queue'}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def _require(condition, code):
    if not condition:
        raise ValueError('history_network_' + code)


def _endpoint(endpoint):
    _require(isinstance(endpoint, dict) and set(endpoint) == {'host', 'port'}, 'endpoint_invalid')
    _require(isinstance(endpoint['host'], str) and bool(endpoint['host']), 'endpoint_invalid')
    try:
        address = ipaddress.IPv4Address(endpoint['host'])
    except (ValueError, TypeError):
        raise ValueError('history_network_endpoint_invalid') from None
    _require(address.is_private and not (address.is_loopback or address.is_link_local
             or address.is_multicast or address.is_unspecified or address.is_reserved), 'endpoint_forbidden')
    _require(type(endpoint['port']) is int and 1 <= endpoint['port'] <= 65535, 'endpoint_invalid')
    return str(address), endpoint['port']


def history_firewall_rules(allowlist):
    """Canonical iptables-save/ip6tables-save filters; no DNS or arbitrary egress."""
    _require(isinstance(allowlist, dict) and set(allowlist) ==
             {'postgres', 'redis', 'doris_sql', 'doris_backend'}, 'allowlist_invalid')
    endpoints = sorted({_endpoint(value) for value in allowlist.values()})
    v4 = ['*filter', ':INPUT DROP [0:0]', ':FORWARD DROP [0:0]', ':OUTPUT DROP [0:0]',
          '-A INPUT -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT']
    # No loopback allow: Docker embedded DNS is loopback too. No inbound listener is needed.
    for host, port in endpoints:
        v4.append(f'-A OUTPUT -d {host}/32 -p tcp -m tcp --dport {port} -j ACCEPT')
    v4.append('COMMIT')
    v6 = ['*filter', ':INPUT DROP [0:0]', ':FORWARD DROP [0:0]', ':OUTPUT DROP [0:0]', 'COMMIT']
    return '\n'.join(v4 + v6) + '\n'


def relay_firewall_rules(relay, network):
    host, port = _endpoint(relay['upstream_endpoint'])
    listen = int(relay['command'][1])
    subnet = network['ipam'][0]['Subnet']
    ipaddress.IPv4Network(subnet)
    v4 = ['*filter', ':INPUT DROP [0:0]', ':FORWARD DROP [0:0]', ':OUTPUT DROP [0:0]',
          '-A INPUT -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT',
          f'-A INPUT -s {subnet} -p tcp -m tcp --dport {listen} -j ACCEPT',
          '-A OUTPUT -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT',
          f'-A OUTPUT -d {host}/32 -p tcp -m tcp --dport {port} -j ACCEPT', 'COMMIT']
    v6 = ['*filter', ':INPUT DROP [0:0]', ':FORWARD DROP [0:0]', ':OUTPUT DROP [0:0]', 'COMMIT']
    return '\n'.join(v4 + v6) + '\n'


def _worker_valid(worker, network):
    _require(isinstance(worker, dict), 'worker_invalid')
    _require(all(isinstance(worker.get(key), str) and worker[key] for key in ('id', 'image', 'started_at', 'name', 'tools_image_id'))
             and type(worker.get('restart_count')) is int and worker['restart_count'] >= 0
             and worker.get('running') is True, 'worker_identity_invalid')
    _require(worker.get('privileged') is False and not worker.get('cap_add')
             and worker.get('cap_drop') == ['ALL']
             and 'no-new-privileges:true' in (worker.get('security_opt') or [])
             and worker.get('readonly_rootfs') is True and worker.get('pid_mode') in ('', 'private')
             and worker.get('ipc_mode') == 'private' and not worker.get('devices')
             and worker.get('has_signing_key') is False, 'worker_privilege_invalid')
    _require(worker.get('network_mode') == network['name'], 'worker_namespace_invalid')
    _require(worker.get('tmpfs') == {'/tmp': 'rw,noexec,nosuid,size=16m'}, 'tmpfs_invalid')
    mounts = worker.get('mounts')
    _require(isinstance(mounts, list) and mounts, 'mounts_invalid')
    _require(all(isinstance(m, dict) and m.get('rw') is False and m.get('type') in ('bind', 'volume')
                 and isinstance(m.get('destination'), str)
                 and m['destination'].startswith('/run/')
                 and isinstance(m.get('source'), str) and bool(m['source'])
                 and 'docker' not in m['destination'].lower() and 'sock' not in m['destination'].lower()
                 for m in mounts), 'mounts_invalid')
    command = worker.get('command')
    _require(command == ['celery', '-A', 'app.celery_app:celery', 'worker', '-Q',
                         'managed_history', '--concurrency=1', '--pool=solo', '--loglevel=INFO'],
             'worker_queue_invalid')
    networks = worker.get('networks')
    _require(isinstance(networks, dict) and set(networks) == {network['name']}, 'worker_network_invalid')
    endpoint = networks[network['name']]
    fields = {'NetworkID', 'EndpointID', 'IPAddress', 'IPPrefixLen', 'Gateway',
              'GlobalIPv6Address', 'GlobalIPv6PrefixLen', 'IPv6Gateway'}
    _require(isinstance(endpoint, dict) and set(endpoint) == fields
             and endpoint.get('NetworkID') == network['id'] and bool(endpoint.get('EndpointID'))
             and endpoint.get('GlobalIPv6Address') == '' and endpoint.get('IPv6Gateway') == ''
             and endpoint.get('GlobalIPv6PrefixLen') == 0, 'worker_endpoint_invalid')
    _endpoint({'host': endpoint['IPAddress'], 'port': 1})


def _relays_valid(relays, routes, network):
    _require(isinstance(relays, dict) and set(relays) == set(routes), 'relays_invalid')
    fixed_targets = {
        'postgres': ('history-relay-postgres', 'etl-agent-postgres-1', 5432, 'etl-agent_default'),
        'redis': ('history-relay-redis', 'etl-agent-redis-1', 6379, 'etl-agent_default'),
        'doris_sql': ('history-relay-sql', 'etl-connector-doris', 9030, 'etl-agent_default'),
        'doris_backend': ('history-relay-backend', 'etl-connector-doris', 8040, 'etl-connectors'),
    }
    for role, relay in relays.items():
        _require(isinstance(relay, dict) and set(relay) == {'id', 'name', 'image', 'started_at',
                 'running', 'restart_count', 'privileged', 'cap_add', 'cap_drop', 'security_opt',
                 'readonly_rootfs', 'pid_mode', 'ipc_mode', 'network_mode', 'devices', 'command',
                 'entrypoint', 'user', 'mounts', 'ports', 'networks', 'forbidden_env', 'upstream',
                 'upstream_endpoint', 'firewall'}, 'relay_invalid')
        _require(isinstance(relay.get('command'), list) and len(relay['command']) == 6
                 and isinstance(relay.get('firewall'), dict)
                 and isinstance(relay.get('upstream'), dict)
                 and isinstance(relay.get('networks'), dict), 'relay_shape_invalid')
        expected_rules = hashlib.sha256(relay_firewall_rules(relay, network).encode()).hexdigest()
        _require(relay['firewall'].get('rules_sha256') == expected_rules
                 and relay['firewall'].get('netns', '').startswith('net:[')
                 and relay['firewall'].get('policy') == 'history-egress/v1', 'relay_firewall_invalid')
        _require(relay.get('forbidden_env') is False, 'relay_environment_invalid')
        upstream = relay.get('upstream', {})
        host, port = _endpoint(relay.get('upstream_endpoint'))
        # Names/ports/bridges are approved roles; addresses come from the
        # trusted receipt's named container endpoint and must match below.
        relay_name, target_name, target_port, bridge_name = fixed_targets[role]
        _require(relay.get('name') == relay_name and upstream.get('name') == target_name
                 and port == target_port,
                 'relay_target_invalid')
        _require(routes[role].get('port') == target_port, 'relay_route_invalid')
        _require(all(relay.get(key) for key in ('id', 'name', 'started_at'))
                 and isinstance(relay.get('image'), str) and relay['image'].startswith('sha256:')
                 and relay.get('running') is True and type(relay.get('restart_count')) is int,
                 'relay_identity_invalid')
        _require(relay.get('privileged') is False and relay.get('cap_add') == []
                 and relay.get('cap_drop') == ['ALL'] and relay.get('readonly_rootfs') is True
                 and 'no-new-privileges:true' in relay.get('security_opt', [])
                 and relay.get('pid_mode') in ('', 'private') and relay.get('ipc_mode') == 'private'
                 and not relay.get('devices') and relay.get('mounts') == [] and relay.get('ports') == {}
                 and relay.get('forbidden_env') is False and relay.get('user') == 'relay',
                 'relay_security_invalid')
        _require(relay.get('entrypoint') == ['python', '/opt/history/history_tcp_relay.py']
                 and relay.get('command') == ['--listen-port', str(routes[role]['port']),
                     '--upstream-host', host, '--upstream-port', str(port)], 'relay_command_invalid')
        networks = relay.get('networks', {})
        _require(set(networks) == {network['name'], bridge_name}
                 and networks[network['name']]['NetworkID'] == network['id']
                 and networks[network['name']]['IPAddress'] == routes[role]['host'], 'relay_topology_invalid')
        other = bridge_name
        upstream_network = upstream.get('networks', {}).get(other, {})
        _require(upstream.get('running') is True and all(upstream.get(key) for key in
                 ('id', 'image', 'started_at'))
                 and upstream_network.get('NetworkID') == networks[other]['NetworkID']
                 and upstream_network.get('IPAddress') == host
                 and all(value.get('EndpointID') and value.get('NetworkID')
                         and not value.get('GlobalIPv6Address')
                         for value in networks.values()), 'relay_upstream_invalid')


def static_receipt(entry, receipt_raw):
    _require(isinstance(entry, dict) and isinstance(receipt_raw, bytes)
             and 0 < len(receipt_raw) <= 1048576
             and hashlib.sha256(receipt_raw).hexdigest() == entry.get('network_receipt_sha256'),
             'receipt_digest_mismatch')
    try:
        receipt = json.loads(receipt_raw)
    except (ValueError, UnicodeDecodeError):
        raise ValueError('history_network_receipt_unparsable') from None
    _require(isinstance(receipt, dict) and receipt.get('schema') == RECEIPT_SCHEMA
             and receipt.get('resource_state') == 'kept'
             and receipt.get('verification_phase') == 'history_network_observed', 'receipt_invalid')
    binding = receipt.get('resource_binding')
    _require(set(entry) == _BINDING | {'network_receipt_sha256'} and isinstance(binding, dict)
             and set(binding) == _BINDING and binding == {key: entry[key] for key in _BINDING}
             and binding.get('worker_role') == 'history' and binding.get('queue') == 'managed_history',
             'resource_binding_mismatch')
    _require(all(isinstance(binding[key], str) and binding[key] for key in
                 ('resource_fingerprint', 'writer_resource_fingerprint', 'physical_cluster_id', 'database')),
             'resource_binding_invalid')
    backend = binding.get('backend_route')
    _require(isinstance(backend, dict) and set(backend) == {'host', 'port', 'backend_id'}
             and isinstance(backend['backend_id'], str) and backend['backend_id'], 'backend_invalid')
    routes = receipt.get('allowlist')
    rules = history_firewall_rules(routes)
    _require(routes['doris_sql'] == binding['sql_route']
             and routes['doris_backend'] == {key: backend[key] for key in ('host', 'port')}, 'route_mismatch')
    network = receipt.get('network')
    _require(isinstance(network, dict) and set(network) == {'name', 'id', 'internal', 'ipam'}
             and network.get('internal') is True and network.get('name') and network.get('id')
             and isinstance(network.get('ipam'), list) and network['ipam'], 'topology_invalid')
    _worker_valid(receipt.get('worker'), network)
    if 'relays' in receipt:
        _relays_valid(receipt['relays'], routes, network)
    firewall = receipt.get('firewall')
    _require(isinstance(firewall, dict) and set(firewall) == {'netns', 'policy', 'rules_sha256'}
             and isinstance(firewall['netns'], str) and firewall['netns'].startswith('net:[')
             and firewall['policy'] == 'history-egress/v1'
             and firewall['rules_sha256'] == hashlib.sha256(rules.encode()).hexdigest(), 'firewall_invalid')
    return receipt


def witness_record(entry, receipt_raw, live, *, now=None):
    """Trusted host calls only after original container and netns observations."""
    receipt = static_receipt(entry, receipt_raw)
    fields = {'worker', 'network', 'firewall'} | ({'relays'} if 'relays' in receipt else set())
    _require(isinstance(live, dict) and set(live) == fields
             and all(live[key] == receipt[key] for key in live), 'live_drift')
    now = now or datetime.now(timezone.utc)
    _require(now.tzinfo is not None, 'timestamp_invalid')
    return {'schema': WITNESS_SCHEMA, 'receipt_sha256': entry['network_receipt_sha256'],
            'observed_at': now.astimezone(timezone.utc).isoformat(), 'live': live}


def verify_history_network(entry: dict, receipt_raw: bytes, *, witness_path: str | None = None,
                           now: datetime | None = None) -> bool:
    """No witness, stale witness or any frozen deployment drift denies admission."""
    static_receipt(entry, receipt_raw)
    path = witness_path if witness_path is not None else os.environ.get('HISTORY_NETWORK_WITNESS_FILE')
    _require(isinstance(path, str) and bool(path), 'witness_missing')
    try:
        raw = Path(path).read_bytes()
        _require(0 < len(raw) <= 1048576, 'witness_invalid')
        record = json.loads(raw)
    except (OSError, ValueError, UnicodeDecodeError):
        raise ValueError('history_network_witness_unreadable') from None
    _require(isinstance(record, dict) and set(record) == {'schema', 'receipt_sha256', 'observed_at', 'live'}
             and record.get('schema') == WITNESS_SCHEMA
             and record.get('receipt_sha256') == entry['network_receipt_sha256'], 'witness_binding_mismatch')
    try:
        observed = datetime.fromisoformat(record['observed_at'])
    except (KeyError, TypeError, ValueError):
        raise ValueError('history_network_timestamp_invalid') from None
    current = now or datetime.now(timezone.utc)
    _require(observed.tzinfo is not None and current.tzinfo is not None, 'timestamp_invalid')
    _require(timedelta(0) <= current - observed <= timedelta(seconds=LIVE_MAX_AGE_SECONDS), 'witness_stale')
    witness_record(entry, receipt_raw, record['live'], now=observed)
    return True
