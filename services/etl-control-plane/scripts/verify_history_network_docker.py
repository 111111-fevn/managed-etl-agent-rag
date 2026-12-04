"""Real isolated Docker admission/drift check; not a managed-run L2 test."""
import argparse
import ipaddress
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from prepare_history_network import prepare
from watch_history_network_witness import docker, inspect_network, start_reader, stop_reader, once
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from app.history_network import verify_history_network


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tools-image', required=True)
    args = parser.parse_args()
    name = 'etl-history-proof-' + os.urandom(6).hex()
    worker, image, peer = name + '-worker', name + ':local', name + '-peer'
    reader = None
    try:
        docker(['network', 'create', '--internal', name])
        with tempfile.TemporaryDirectory(prefix=name) as directory:
            path = Path(directory)
            command = ['celery', '-A', 'app.celery_app:celery', 'worker', '-Q', 'managed_history',
                       '--concurrency=1', '--pool=solo', '--loglevel=INFO']
            (path / 'Dockerfile').write_text('FROM ' + args.tools_image + '\nENTRYPOINT ' +
                json.dumps(['/venv/bin/python3', '-c', 'import time; time.sleep(300)']) + '\nCMD ' +
                json.dumps(command) + '\n')
            docker(['build', '-q', '-t', image, str(path)])
            docker(['run', '-d', '--name', worker, '--network', name, '--cap-drop', 'ALL',
                    '--read-only', '--security-opt', 'no-new-privileges:true', '--ipc', 'private',
                    '--tmpfs', '/tmp:rw,noexec,nosuid,size=16m',
                    '--mount', 'type=bind,src=' + str(path.resolve()) + ',dst=/run/history,readonly', image])
            network = inspect_network(name)
            hosts = iter(ipaddress.IPv4Network(network['ipam'][0]['Subnet']).hosts())
            endpoints = [str(next(hosts)) for _ in range(6)]
            server = ('import http.server,threading; '
                      'a=http.server.ThreadingHTTPServer(("0.0.0.0",8040),http.server.BaseHTTPRequestHandler); '
                      'b=http.server.ThreadingHTTPServer(("0.0.0.0",8041),http.server.BaseHTTPRequestHandler); '
                      'threading.Thread(target=a.serve_forever,daemon=True).start(); b.serve_forever()')
            docker(['run', '-d', '--name', peer, '--network', name, '--ip', endpoints[3],
                    '--entrypoint', '/venv/bin/python3', args.tools_image, '-c', server])
            binding = {'resource_fingerprint': 'a' * 64, 'writer_resource_fingerprint': 'b' * 64,
                       'physical_cluster_id': 'network-protocol-only', 'database': 'network_protocol_only',
                       'backend_route': {'host': endpoints[3], 'port': 8040, 'backend_id': 'protocol-only'},
                       'sql_route': {'host': endpoints[2], 'port': 9030},
                       'worker_role': 'history', 'queue': 'managed_history', 'network_receipt_sha256': ''}
            allowlist = {'postgres': {'host': endpoints[4], 'port': 5432},
                         'redis': {'host': endpoints[5], 'port': 6379},
                         'doris_sql': binding['sql_route'],
                         'doris_backend': {'host': endpoints[3], 'port': 8040}}
            deployment = path / 'deployment.json'
            deployment.write_text(json.dumps({'format': 'history-worker-deployment/v1',
                'parent_manifest_sha256': '0' * 64, 'resources': {'proof': binding}}))
            (path / 'allowlist.json').write_text(json.dumps(allowlist))
            prepare(SimpleNamespace(container=worker, tools_image=args.tools_image, deployment=deployment,
                resource_id='proof', allowlist=path / 'allowlist.json', receipt=path / 'receipt.json',
                witness=path / 'witness.json'))
            entry = json.loads(deployment.read_bytes())['resources']['proof']
            raw = (path / 'receipt.json').read_bytes()
            assert verify_history_network(entry, raw, witness_path=str(path / 'witness.json'))
            probe = r'''
import socket,sys
host=sys.argv[1]
with socket.create_connection((host,8040),timeout=1): pass
for address,port in ((host,8041),('169.254.169.254',80),('8.8.8.8',443),('127.0.0.11',53)):
    try:
        with socket.create_connection((address,port),timeout=0.2): pass
    except OSError: pass
    else: raise AssertionError('unapproved route admitted: '+address+':'+str(port))
'''
            docker(['exec', worker, '/venv/bin/python3', '-c', probe, endpoints[3]])
            receipt = json.loads(raw)
            reader = start_reader(receipt)
            once(entry, raw, path / 'witness.json', reader)
            docker(['exec', reader, 'iptables', '-A', 'OUTPUT', '-d', '8.8.8.8', '-j', 'ACCEPT'])
            try:
                once(entry, raw, path / 'witness.json', reader)
            except ValueError:
                pass
            else:
                raise AssertionError('real firewall drift admitted')
            print('PASS real Docker receipt/witness and firewall drift; real_l2_claim=false')
    finally:
        if reader:
            stop_reader(reader)
        # Only UUID-scoped resources created above are removed.
        try:
            docker(['rm', '-f', worker, peer])
        finally:
            docker(['network', 'rm', name])
            docker(['image', 'rm', image])


if __name__ == '__main__':
    main()
