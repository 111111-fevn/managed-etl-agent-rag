"""Relay receipt/live-drift behavioral checks; no real L2 claim."""
import copy
import hashlib
import tempfile
from pathlib import Path
from verify_history_network_fixtures import fixture
from app.history_network import (canonical, history_firewall_rules, relay_firewall_rules,
                                 verify_history_network, witness_record)


def main():
    entry, receipt, _ = fixture()
    # The base fixture aliases entry and receipt.resource_binding; adding the
    # receipt hash must not contaminate later frozen negative-case bindings.
    entry = copy.deepcopy(entry)
    receipt['relays'] = {}
    targets = [('postgres', 'history-relay-postgres', 'etl-agent-postgres-1', '172.19.0.2', 5432, 'etl-agent_default'),
               ('redis', 'history-relay-redis', 'etl-agent-redis-1', '172.19.0.3', 6379, 'etl-agent_default'),
               ('doris_sql', 'history-relay-sql', 'etl-connector-doris', '172.19.0.5', 9030, 'etl-agent_default'),
               ('doris_backend', 'history-relay-backend', 'etl-connector-doris', '172.20.0.10', 8040, 'etl-connectors')]
    endpoint = receipt['worker']['networks']['history-private']
    for role, name, upstream, host, port, bridge in targets:
        private = {**endpoint, 'IPAddress': receipt['allowlist'][role]['host']}
        other = {**endpoint, 'NetworkID': bridge, 'IPAddress': '172.19.0.99'}
        relay = {'id': name, 'name': name, 'image': 'sha256:' + '9'*64, 'started_at': 'now',
            'running': True, 'restart_count': 0, 'privileged': False, 'cap_add': [], 'cap_drop': ['ALL'],
            'security_opt': ['no-new-privileges:true'], 'readonly_rootfs': True, 'pid_mode': '',
            'ipc_mode': 'private', 'network_mode': 'history-private', 'devices': [],
            'command': ['--listen-port', str(port), '--upstream-host', host, '--upstream-port', str(port)],
            'entrypoint': ['python', '/opt/history/history_tcp_relay.py'], 'user': 'relay',
            'mounts': [], 'ports': {}, 'networks': {'history-private': private, bridge: other},
            'forbidden_env': False, 'upstream_endpoint': {'host': host, 'port': port},
            'upstream': {'id': upstream, 'name': upstream, 'image': 'sha256:upstream', 'started_at': 'now',
                         'running': True, 'restart_count': 0,
                         'networks': {bridge: {**other, 'IPAddress': host}}}}
        relay['firewall'] = {'netns': 'net:[123]', 'policy': 'history-egress/v1',
            'rules_sha256': hashlib.sha256(relay_firewall_rules(relay, receipt['network']).encode()).hexdigest()}
        receipt['relays'][role] = relay
    receipt['firewall']['rules_sha256'] = hashlib.sha256(history_firewall_rules(receipt['allowlist']).encode()).hexdigest()
    raw = canonical(receipt)
    entry['network_receipt_sha256'] = hashlib.sha256(raw).hexdigest()
    live = {key: copy.deepcopy(receipt[key]) for key in ('worker', 'network', 'firewall', 'relays')}
    with tempfile.TemporaryDirectory() as directory:
        witness = Path(directory) / 'witness.json'
        witness.write_bytes(canonical(witness_record(entry, raw, live)))
        assert verify_history_network(entry, raw, witness_path=str(witness))

        # Re-freeze malformed receipts with matching live facts so denial cannot
        # be attributed merely to a stale digest or live/receipt inequality.
        def invalid_target(label, mutate):
            invalid = copy.deepcopy(receipt)
            relay = invalid['relays']['doris_sql']
            mutate(relay)
            relay['firewall']['rules_sha256'] = hashlib.sha256(
                relay_firewall_rules(relay, invalid['network']).encode()).hexdigest()
            bad_raw = canonical(invalid)
            bad_entry = {**entry, 'network_receipt_sha256': hashlib.sha256(bad_raw).hexdigest()}
            bad_live = {key: copy.deepcopy(invalid[key]) for key in ('worker', 'network', 'firewall', 'relays')}
            try:
                record = witness_record(bad_entry, bad_raw, bad_live)
                witness.write_bytes(canonical(record))
                verify_history_network(bad_entry, bad_raw, witness_path=str(witness))
            except ValueError:
                return
            raise AssertionError('unapproved upstream admitted: ' + label)

        invalid_target('relay name', lambda r: r.update(name='other-relay'))
        invalid_target('upstream name', lambda r: r['upstream'].update(name='other-doris'))
        invalid_target('upstream port', lambda r: (
            r['upstream_endpoint'].update(port=9031), r['command'].__setitem__(5, '9031')))
        invalid_target('wrong bridge', lambda r: (
            r['networks'].__setitem__('other-bridge', r['networks'].pop('etl-agent_default')),
            r['upstream']['networks'].__setitem__('other-bridge',
                r['upstream']['networks'].pop('etl-agent_default'))))
        invalid_target('endpoint differs from named upstream', lambda r: (
            r['upstream_endpoint'].update(host='172.19.0.6'), r['command'].__setitem__(3, '172.19.0.6')))
        invalid_target('upstream differs from endpoint', lambda r:
            r['upstream']['networks']['etl-agent_default'].update(IPAddress='172.19.0.6'))
        invalid_target('upstream NetworkID differs', lambda r:
            r['upstream']['networks']['etl-agent_default'].update(NetworkID='other-network'))
        invalid_target('relay EndpointID missing', lambda r:
            r['networks']['etl-agent_default'].update(EndpointID=''))
        # Invalid endpoint syntax is rejected by the public gate before any
        # firewall evidence could be constructed for it.
        for host in ('', 'not-an-ip', '::1', None, 2886926341):
            invalid = copy.deepcopy(receipt)
            invalid['relays']['doris_sql']['upstream_endpoint']['host'] = host
            bad_raw = canonical(invalid)
            bad_entry = {**entry, 'network_receipt_sha256': hashlib.sha256(bad_raw).hexdigest()}
            try:
                witness_record(bad_entry, bad_raw, live)
            except ValueError as error:
                assert str(error) == 'history_network_endpoint_invalid', (host, str(error))
            else:
                raise AssertionError('invalid IPv4 endpoint admitted: ' + repr(host))
        baseline = witness_record(entry, raw, live)
        for field, value in (('id', 'recreated'), ('image', 'sha256:replaced'),
                             ('started_at', 'later'), ('restart_count', 1)):
            drifted = copy.deepcopy(baseline)
            drifted['live']['relays']['doris_sql']['upstream'][field] = value
            witness.write_bytes(canonical(drifted))
            try:
                verify_history_network(entry, raw, witness_path=str(witness))
            except ValueError as error:
                assert str(error) == 'history_network_live_drift'
            else:
                raise AssertionError('upstream identity drift admitted: ' + field)
        for field in ('NetworkID', 'EndpointID', 'IPAddress'):
            drifted = copy.deepcopy(baseline)
            drifted['live']['relays']['doris_sql']['upstream']['networks']['etl-agent_default'][field] = 'changed'
            witness.write_bytes(canonical(drifted))
            try:
                verify_history_network(entry, raw, witness_path=str(witness))
            except ValueError as error:
                assert str(error) == 'history_network_live_drift'
            else:
                raise AssertionError('upstream endpoint drift admitted: ' + field)
        witness.write_bytes(canonical(baseline))
        for field, value in [('id', 'replaced'), ('image', 'sha256:changed'), ('restart_count', 1),
                             ('command', []), ('mounts', [{}]), ('forbidden_env', True),
                             ('firewall', {}), ('networks', {}), ('upstream', {})]:
            drift = copy.deepcopy(live)
            drift['relays']['postgres'][field] = value
            try:
                witness_record(entry, raw, drift)
            except ValueError:
                pass
            else:
                raise AssertionError('relay drift admitted: ' + field)
            invalid = copy.deepcopy(receipt)
            invalid['relays']['postgres'][field] = value
            bad_raw = canonical(invalid)
            bad_entry = {**entry, 'network_receipt_sha256': hashlib.sha256(bad_raw).hexdigest()}
            if field not in ('id', 'image', 'restart_count'):
                try:
                    witness_record(bad_entry, bad_raw, drift)
                except (ValueError, KeyError, IndexError):
                    pass
                else:
                    raise AssertionError('invalid frozen relay admitted: ' + field)
    print('PASS fixed relay admission and identity/security/firewall/upstream drift; real_l2_claim=false')

if __name__ == '__main__':
    main()
