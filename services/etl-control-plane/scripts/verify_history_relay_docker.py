"""Owned relay real TCP/firewall witness check; never submits a managed Run."""
import base64
import hashlib
import ipaddress
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from prepare_history_network import prepare
from watch_history_network_witness import (docker, inspect_network, start_reader, stop_reader,
                                            once, RELAY_READERS)
from app.history_network import verify_history_network
from deploy_history_worker import ROLES, resolve_upstreams

TOOLS = 'etl-real-network-5121373eca05-tools:local'

def main():
    existing = set(docker(['ps','-a','--format','{{.Names}}']).splitlines())
    assert not existing.intersection(row[1] for row in ROLES), 'owned relay names already occupied'
    upstreams = resolve_upstreams()
    name = 'etl-history-relay-proof-' + os.urandom(6).hex()
    created = []
    reader = None
    network_created = False
    image_created = False
    try:
        docker(['network','create','--internal', name])
        network_created = True
        network = inspect_network(name)
        addresses = list(ipaddress.IPv4Network(network['ipam'][0]['Subnet']).hosts())[:10]
        with tempfile.TemporaryDirectory(prefix=name) as directory:
            path = Path(directory)
            # Test image uses the same immutable relay program and user/entrypoint contract.
            (path/'history_tcp_relay.py').write_bytes((Path(__file__).parent/'history_tcp_relay.py').read_bytes())
            (path/'Dockerfile.relay').write_text('FROM '+TOOLS+'\nRUN adduser --disabled-password --gecos \"\" relay\nCOPY history_tcp_relay.py /opt/history/history_tcp_relay.py\nUSER relay\nENTRYPOINT [\"python\", \"/opt/history/history_tcp_relay.py\"]\n')
            docker(['build','-q','-f',str(path/'Dockerfile.relay'),'-t',name+':local',str(path)])
            image_created = True
            image = json.loads(docker(['image','inspect','--format','{{json .Id}}',name+':local']))
            command=['celery','-A','app.celery_app:celery','worker','-Q','managed_history','--concurrency=1','--pool=solo','--loglevel=INFO']
            (path/'Dockerfile.worker').write_text('FROM '+TOOLS+'\nENTRYPOINT [\"/venv/bin/python3\", \"-c\", \"import time; time.sleep(300)\"]\nCMD '+json.dumps(command)+'\n')
            docker(['build','-q','-f',str(path/'Dockerfile.worker'),'-t',name+'-worker:local',str(path)])
            image_created = True
            relays = {}
            allowlist = {}
            for i,(role,container,upstream,port,bridge) in enumerate(ROLES):
                host = upstreams[role]['host']
                route = str(addresses[i+2])
                docker(['run','-d','--name',container,'--network',name,'--ip',route,
                        '--cap-drop','ALL','--read-only','--security-opt','no-new-privileges:true',
                        '--ipc','private',image,'--listen-port',str(port),'--upstream-host',host,'--upstream-port',str(port)])
                created.append(container)
                docker(['network','connect',bridge,container])
                relays[role]={'name':container,'upstream_container':upstream,
                    'upstream_endpoint':{'host':host,'port':port},'image_id':image}
                allowlist[role]={'host':route,'port':port}
            worker=name+'-worker'
            docker(['run','-d','--name',worker,'--network',name,'--cap-drop','ALL','--read-only',
                '--security-opt','no-new-privileges:true','--ipc','private','--tmpfs','/tmp:rw,noexec,nosuid,size=16m',
                '--mount','type=bind,src='+str(path.resolve())+',dst=/run/history,readonly',name+'-worker:local'])
            created.append(worker)
            entry={'resource_fingerprint':'a'*64,'writer_resource_fingerprint':'b'*64,
                'physical_cluster_id':'relay-protocol-only','database':'protocol_only',
                'backend_route':{**allowlist['doris_backend'],'backend_id':'protocol-only'},
                'sql_route':allowlist['doris_sql'],'worker_role':'history','queue':'managed_history',
                'network_receipt_sha256':''}
            deployment=path/'deployment.json'
            deployment.write_text(json.dumps({'format':'history-worker-deployment/v1','parent_manifest_sha256':'0'*64,
                                               'resources':{'proof':entry},'relays':relays}))
            (path/'allowlist.json').write_text(json.dumps(allowlist))
            prepare(SimpleNamespace(container=worker,tools_image=TOOLS,deployment=deployment,resource_id='proof',
                allowlist=path/'allowlist.json',receipt=path/'receipt.json',witness=path/'witness.json'))
            raw=(path/'receipt.json').read_bytes()
            entry=json.loads(deployment.read_bytes())['resources']['proof']
            assert verify_history_network(entry,raw,witness_path=str(path/'witness.json'))
            probe='import socket,json,sys; endpoints=json.loads(sys.argv[1]); '+                   '[socket.create_connection((e["host"],e["port"]),timeout=2).close() for e in endpoints.values()]'
            docker(['exec',worker,'/venv/bin/python3','-c',probe,json.dumps(allowlist)])
            receipt=json.loads(raw)
            reader=start_reader(receipt)
            once(entry,raw,path/'witness.json',reader)
            blocked = '''import socket
for host,port in [('127.0.0.11',53),('8.8.8.8',443),('169.254.169.254',80)]:
    try: socket.create_connection((host,port),timeout=0.1).close()
    except OSError: pass
    else: raise AssertionError('extra egress admitted')
'''
            docker(['exec',ROLES[0][1],'python','-c',blocked])
            docker(['exec',RELAY_READERS[reader]['postgres'],'iptables','-A','OUTPUT','-d','8.8.8.8','-j','ACCEPT'])
            try: once(entry,raw,path/'witness.json',reader)
            except ValueError: pass
            else: raise AssertionError('relay firewall drift admitted')
            print('PASS four real fixed relays TCP + original identity witness + DNS/public/metadata deny + firewall drift; real_l2_claim=false')
    finally:
        if reader: stop_reader(reader)
        if created: docker(['rm','-f',*created])
        if network_created: docker(['network','rm',name])
        if image_created: docker(['image','rm',name+':local',name+'-worker:local'])

if __name__ == '__main__': main()
