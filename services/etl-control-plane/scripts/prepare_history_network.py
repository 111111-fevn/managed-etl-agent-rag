"""Trusted host bootstrap for an inert dedicated history worker (never a shared worker)."""
import argparse
import hashlib
import json
import sys
from pathlib import Path
from watch_history_network_witness import (docker, inspect_network, inspect_worker, observe,
                                           start_reader, stop_reader, once, RELAY_READERS)
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from app.history_network import canonical, history_firewall_rules, relay_firewall_rules, static_receipt

# Clear Docker DNS and every non-filter rule before installing the exact filters.
INSTALL_SCRIPT = r'''
import base64,subprocess,sys
rules = base64.b64decode(sys.argv[1]).decode()
filters = rules.split('*filter')[1:]
for version, body in zip(('', '6'), filters):
    prefix = 'ip' + version + 'tables'
    existing = subprocess.check_output([prefix + '-save'], text=True)
    for block in existing.split('*')[1:]:
        lines = block.splitlines()
        table = lines[0]
        if table == 'filter':
            continue
        kept = [line for line in lines[1:] if line.startswith(':') and ' - ' not in line]
        subprocess.run([prefix + '-restore'], input='*' + table + '\n' + '\n'.join(kept) + '\nCOMMIT\n',
                       text=True, check=True)
    subprocess.run([prefix + '-restore'], input='*filter' + body, text=True, check=True)
'''


def prepare(args):
    import base64
    document = json.loads(args.deployment.read_bytes())
    if document.get('format') != 'history-worker-deployment/v1':
        raise ValueError('history_network_deployment_format_invalid')
    entry = document['resources'][args.resource_id]
    binding = {k: v for k, v in entry.items() if k != 'network_receipt_sha256'}
    image = json.loads(docker(['image', 'inspect', '--format', '{{json .Id}}', args.tools_image]))
    seed = {'worker': {'name': args.container, 'tools_image_id': image}}
    worker = inspect_worker(seed)
    # Bootstrap targets an inert container with the exact final Celery command and readonly configs.
    network = inspect_network(worker['network_mode'])
    receipt = {'schema': 'history-network-receipt/v1', 'resource_state': 'kept',
               'verification_phase': 'history_network_observed', 'resource_binding': binding,
               'worker': worker, 'network': network, 'allowlist': json.loads(args.allowlist.read_bytes())}
    if 'relays' in document:
        from history_relay_observer import inspect_relays, relay_specs
        receipt['relays'] = inspect_relays(relay_specs(document['relays']))
    rules = history_firewall_rules(receipt['allowlist'])
    # Validate scope/security before any NET_ADMIN helper can change a namespace.
    receipt['firewall'] = {'netns': 'net:[preflight]', 'policy': 'history-egress/v1',
                           'rules_sha256': hashlib.sha256(rules.encode()).hexdigest()}
    for relay in receipt.get('relays', {}).values():
        relay['firewall'] = {'netns': 'net:[preflight]', 'policy': 'history-egress/v1',
            'rules_sha256': hashlib.sha256(relay_firewall_rules(relay, network).encode()).hexdigest()}
    preflight = canonical(receipt)
    static_receipt({**entry, 'network_receipt_sha256': hashlib.sha256(preflight).hexdigest()}, preflight)
    reader = start_reader(receipt)
    try:
        docker(['exec', reader, '/venv/bin/python3', '-c', INSTALL_SCRIPT,
                base64.b64encode(rules.encode()).decode()])
        for role, relay_reader in RELAY_READERS.get(reader, {}).items():
            rules = relay_firewall_rules(receipt['relays'][role], network)
            docker(['exec', relay_reader, '/venv/bin/python3', '-c', INSTALL_SCRIPT,
                    base64.b64encode(rules.encode()).decode()])
        live = observe(receipt, reader)
        receipt['firewall'] = live['firewall']
        if 'relays' in receipt:
            receipt['relays'] = live['relays']
            for role, relay in receipt['relays'].items():
                if relay['firewall']['rules_sha256'] != hashlib.sha256(relay_firewall_rules(relay, network).encode()).hexdigest():
                    raise ValueError('history_network_relay_firewall_install_mismatch')
        raw = canonical(receipt)
        entry['network_receipt_sha256'] = hashlib.sha256(raw).hexdigest()
        static_receipt(entry, raw)
        args.receipt.write_bytes(raw)
        temporary = args.deployment.with_name(args.deployment.name + '.tmp')
        temporary.write_bytes(canonical(document))
        temporary.replace(args.deployment)
        once(entry, raw, args.witness, reader)
    finally:
        stop_reader(reader)
    print(json.dumps({'schema': receipt['schema'], 'receipt_sha256': entry['network_receipt_sha256']}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--container', required=True)
    parser.add_argument('--tools-image', required=True)
    parser.add_argument('--deployment', type=Path, required=True)
    parser.add_argument('--resource-id', required=True)
    parser.add_argument('--allowlist', type=Path, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--witness', type=Path, required=True)
    args = parser.parse_args()
    prepare(args)


if __name__ == '__main__':
    main()
