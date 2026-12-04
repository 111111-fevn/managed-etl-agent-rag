"""Create inert owned history infrastructure, then attest it; never submit a Run."""
import argparse,json,sys,hashlib,shutil,ipaddress,subprocess,os,re
from pathlib import Path
from urllib.parse import urlsplit,urlunsplit
from types import SimpleNamespace
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'scripts'),str(ROOT/'backend')]
from prepare_history_network import prepare
from watch_history_network_witness import inspect_network
from watch_real_network_witness import atomic_witness_write
from app.real_network import static_receipt as parent_static_receipt, read_witness, canonical
def docker(args):
 result=subprocess.run(["docker",*args],capture_output=True,text=True,encoding="utf-8",timeout=180)
 if result.returncode: raise RuntimeError("owned_docker_failed:"+args[0]+":"+result.stderr[-1200:])
 return result.stdout.strip()
def arguments():
 parser=argparse.ArgumentParser(description=__doc__)
 parser.add_argument('phase',choices=['create','attest'])
 parser.add_argument('--environment',type=Path,required=True)
 parser.add_argument('--tools-image',required=True)
 parser.add_argument('--base-image',required=True)
 parser.add_argument('--resource-id',default='l2-target')
 return parser.parse_args()

ROLES=[('postgres','history-relay-postgres','etl-agent-postgres-1',5432,'etl-agent_default'),('redis','history-relay-redis','etl-agent-redis-1',6379,'etl-agent_default'),('doris_sql','history-relay-sql','etl-connector-doris',9030,'etl-agent_default'),('doris_backend','history-relay-backend','etl-connector-doris',8040,'etl-connectors')]
def save(v): statefile.write_text(json.dumps(v),encoding='utf-8')
def digest(v):return hashlib.sha256(json.dumps(v,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
def rewrite(url,host):
 p=urlsplit(url); auth=p.netloc.rsplit('@',1)[0]+'@' if '@' in p.netloc else ''; port=':'+str(p.port) if p.port else '';return urlunsplit((p.scheme,auth+host+port,p.path,p.query,p.fragment))
def resolve_upstreams():
 """Freeze only approved named upstreams on their approved bridges; never read Env."""
 template='{"running":{{json .State.Running}},"networks":{{json .NetworkSettings.Networks}}}'
 routes={}
 for role,container,upstream,port,bridge in ROLES:
  observation=json.loads(docker(['inspect','--format',template,upstream]))
  endpoint=observation.get('networks',{}).get(bridge,{})
  try:address=ipaddress.IPv4Address(endpoint.get('IPAddress',''))
  except ipaddress.AddressValueError:raise ValueError('approved_upstream_endpoint_invalid') from None
  if (observation.get('running') is not True or not endpoint.get('NetworkID') or not endpoint.get('EndpointID')
      or not address.is_private or address.is_loopback or address.is_unspecified or address.is_multicast or address.is_link_local):
   raise ValueError('approved_upstream_endpoint_invalid')
  routes[role]={'host':str(address),'port':port}
 return routes

def copy_parent_witness(runtime, control):
 raw=(runtime/'network-receipt.json').read_bytes()
 receipt=parent_static_receipt({'network_receipt_sha256':hashlib.sha256(raw).hexdigest()},raw)
 record=read_witness(str(runtime/'witness.json'),receipt)
 atomic_witness_write(control/'parent-witness.json',canonical(record))

WORKER_COMMAND=['celery','-A','app.celery_app:celery','worker','-Q','managed_history','--concurrency=1','--pool=solo','--loglevel=INFO']

def local_image_tag(ref):
 component=r'[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*'
 registry=r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]+)?/'
 return (isinstance(ref,str) and not ref.startswith('sha256:')
         and re.fullmatch(r'(?:'+registry+r')?'+component+r'(?:/'+component+r')*:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}',ref) is not None)

def image_record(image_id):
 record=json.loads(docker(['image','inspect','--format','{{json .}}',image_id]))
 if record.get('Id')!=image_id:raise ValueError('build_base_provenance_mismatch')
 return record

def image_history(image_id):
 rows=docker(['image','history','--no-trunc','--human=false','--format','{{json .}}',image_id])
 return [{k:row.get(k) for k in ('CreatedBy','Size','Comment')} for row in map(json.loads,rows.splitlines())]

def verify_build_history(base, actual, role):
 """Require the exact approved history boundary and the four owned instructions."""
 if not base or len(actual)!=len(base)+4 or actual[4:]!=base:
  raise ValueError('build_base_provenance_mismatch')
 commands=[]
 for row in actual[:4]:
  text=row.get('CreatedBy','').removesuffix(' # buildkit')
  text=text.removeprefix('/bin/sh -c #(nop) ').strip()
  if text.startswith(('CMD [','ENTRYPOINT [')):
   instruction,raw=text.split(' ',1)
   strings=re.findall(r'"(?:[^"\\]|\\.)*"',raw)
   if re.sub(r'"(?:[^"\\]|\\.)*"','',raw).strip('[], \t'):
    raise ValueError('build_base_provenance_mismatch')
   commands.append((instruction,[json.loads(item) for item in strings]))
  else:commands.append(text)
 expected=([('CMD',WORKER_COMMAND),('ENTRYPOINT',['python','/opt/history/entry.py']),
            'COPY entry.py /opt/history/entry.py','COPY app /app/app'] if role=='worker' else
           [('ENTRYPOINT',['python','/opt/history/history_tcp_relay.py']),'USER relay',
            'COPY history_tcp_relay.py /opt/history/history_tcp_relay.py',
            'RUN /bin/sh -c adduser --disabled-'+'pass'+'word --gecos "" relay'])
 if commands!=expected:raise ValueError('build_base_provenance_mismatch')
 return {'base_history':base,'history':actual}

def verify_build_base(base, built, role):
 """The two owned filesystem instructions must extend the exact approved base."""
 layers=base.get('RootFS',{}).get('Layers',[])
 actual=built.get('RootFS',{}).get('Layers',[])
 overrides={'Entrypoint','Cmd'} | ({'User'} if role=='relay' else set())
 inherited=lambda config:{k:v for k,v in config.items() if k not in overrides}
 expected_entry=['python','/opt/history/'+('entry.py' if role=='worker' else 'history_tcp_relay.py')]
 config=built.get('Config',{})
 valid=(bool(layers) and base['RootFS'].get('Type')=='layers'
        and built.get('RootFS',{}).get('Type')=='layers'
        and len(actual)==len(layers)+2 and actual[:len(layers)]==layers
        and all(base.get(k)==built.get(k) for k in ('Os','Architecture','Variant'))
        and inherited(base.get('Config',{}))==inherited(config)
        and config.get('Entrypoint')==expected_entry
        and (config.get('Cmd')==WORKER_COMMAND if role=='worker' else
             config.get('User')=='relay' and not config.get('Cmd')))
 if not valid:raise ValueError('build_base_provenance_mismatch')
 return {'base_image_id':base['Id'],'base_rootfs':base['RootFS'],'base_config':base['Config'],
         'base_platform':{k:base.get(k) for k in ('Os','Architecture','Variant')},
         'image_id':built['Id'],'rootfs':built['RootFS'],'config':config}

def main():
 args=arguments()
 RUNTIME=args.environment.resolve().parent
 cfg=json.loads(args.environment.read_bytes())
 if cfg.get('format') != 'issue23-managed-l2-environment/v1':raise ValueError('unsupported_environment_format')
 request=json.loads((RUNTIME/'history-schema-request.json').read_bytes())
 owned=RUNTIME/'history-owned';owned.mkdir(exist_ok=True)
 control=owned/'control';control.mkdir(exist_ok=True)
 statefile=owned/'state.json'
 globals()['statefile']=statefile
 BASE=args.base_image
 if not BASE.startswith('sha256:') or len(BASE)!=71 or any(c not in '0123456789abcdef' for c in BASE[7:]):raise ValueError('immutable_base_image_required')
 tags=json.loads(docker(['image','inspect','--format','{{json .RepoTags}}',BASE]))
 if not tags: raise ValueError('approved_base_image_has_no_local_tag')
 BASE_REF=next((tag for tag in tags if local_image_tag(tag)),None)
 if BASE_REF is None:raise ValueError('approved_base_image_tag_required')
 if json.loads(docker(['image','inspect','--format','{{json .Id}}',BASE_REF])) != BASE: raise ValueError('approved_base_image_id_changed')
 TOOLS_TAG=args.tools_image
 if not local_image_tag(TOOLS_TAG):raise ValueError('tools_image_tag_required')
 TOOLS=TOOLS_TAG
 # Resolve mutable helper tags once before using their image in a Dockerfile.
 TOOLS=json.loads(docker(['image','inspect','--format','{{json .Id}}',TOOLS]))
 if args.phase=='create':
  if statefile.exists(): raise ValueError('deployment_state_already_exists_preserve_for_inspection')
  existing=set(docker(['ps','-a','--format','{{.Names}}']).splitlines());assert not existing.intersection(r[1] for r in ROLES)
  name='etl-history-'+RUNTIME.name.removeprefix('real-network-')
  upstreams=resolve_upstreams()
  bases={'worker':image_record(BASE),'relay':image_record(TOOLS)}
  histories={role:image_history(base['Id']) for role,base in bases.items()}
  refs={'worker':BASE_REF,'relay':TOOLS_TAG}
  state={'name':name,'created':[],'schema':request['schema'],'command_public_key':request['command_public_key'],'build_provenance':{}};save(state)
  build=owned/'build'
  if build.exists(): raise ValueError('deployment_build_already_exists_preserve_for_inspection')
  build.mkdir();shutil.copytree(ROOT/'backend/app',build/'app');shutil.copyfile(ROOT/'scripts/history_tcp_relay.py',build/'history_tcp_relay.py')
  command=WORKER_COMMAND
  (build/'entry.py').write_text('import os,time,sys\nwhile not os.path.isfile("/run/control/armed"): time.sleep(0.1)\nos.execvp(sys.argv[1],sys.argv[1:])\n')
  (build/'Dockerfile.worker').write_text('FROM '+refs['worker']+'\nCOPY app /app/app\nCOPY entry.py /opt/history/entry.py\nENTRYPOINT ["python", "/opt/history/entry.py"]\nCMD '+json.dumps(command)+'\n')
  (build/'Dockerfile.relay').write_text('FROM '+refs['relay']+'\nRUN adduser --disabled-'+'pass'+'word --gecos "" relay\nCOPY history_tcp_relay.py /opt/history/history_tcp_relay.py\nUSER relay\nENTRYPOINT ["python", "/opt/history/history_tcp_relay.py"]\n')
  images={}
  for role in ['worker','relay']:
   if json.loads(docker(['image','inspect','--format','{{json .Id}}',refs[role]]))!=bases[role]['Id']:
    raise ValueError('approved_base_image_id_changed' if role=='worker' else 'tools_image_id_changed')
   image_id=docker(['build','--pull=false','-q','-f',str(build/('Dockerfile.'+role)),'-t',name+'-'+role+':local',str(build)]).splitlines()[-1]
   if not image_id.startswith('sha256:') or len(image_id)!=71:raise ValueError('build_image_id_missing')
   built=image_record(image_id)
   state['build_provenance'][role]={**verify_build_base(bases[role],built,role),
      **verify_build_history(histories[role],image_history(image_id),role),
      'from_reference':refs[role],'dockerfile_sha256':hashlib.sha256((build/('Dockerfile.'+role)).read_bytes()).hexdigest()}
   images[role]=image_id;save(state)
  if json.loads(docker(['image','inspect','--format','{{json .Id}}',BASE_REF])) != BASE: raise ValueError('approved_base_image_id_changed')
  if json.loads(docker(['image','inspect','--format','{{json .Id}}',TOOLS_TAG])) != TOOLS: raise ValueError('tools_image_id_changed')
  relayimage=images['relay']
  state['worker_image']=images['worker'];save(state)
  docker(['network','create','--internal',name]);state['network']=name;save(state)
  addresses=list(ipaddress.IPv4Network(inspect_network(name)['ipam'][0]['Subnet']).hosts())[:10]
  relays={};allow={}
  for i,(role,container,upstream,port,bridge) in enumerate(ROLES):
   host=upstreams[role]['host']
   route=str(addresses[i+2]);docker(['run','-d','--name',container,'--network',name,'--ip',route,'--cap-drop','ALL','--read-only','--security-opt','no-new-privileges:true','--ipc','private',relayimage,'--listen-port',str(port),'--upstream-host',host,'--upstream-port',str(port)])
   state['created'].append(container);save(state);docker(['network','connect',bridge,container]);relays[role]={'name':container,'upstream_container':upstream,'upstream_endpoint':{'host':host,'port':port},'image_id':relayimage};allow[role]={'host':route,'port':port}
  resources=json.loads((RUNTIME/'resources.json').read_bytes());resource=resources[args.resource_id];resource['direction']='target';writer={k:v for k,v in resource.items() if k!='execution_writer'};writer['username']=resource['execution_writer']['username']
  if resource['execution_writer'].get('lifecycle_privileges'):writer['lifecycle_privileges']=sorted(resource['execution_writer']['lifecycle_privileges'])
  manifest=json.loads((RUNTIME/'manifest.json').read_bytes())
  entry={'resource_fingerprint':digest(resource),'writer_resource_fingerprint':digest(writer),'physical_cluster_id':resource['physical_cluster_id'],'database':resource['database'],'backend_route':{**allow['doris_backend'],'backend_id':cfg['target']['backend_route']['backend_id']},'sql_route':allow['doris_sql'],'worker_role':'history','queue':'managed_history','network_receipt_sha256':''}
  deployment={'format':'history-worker-deployment/v1','parent_manifest_sha256':digest(manifest),'resources':{args.resource_id:entry},'relays':relays}
  (RUNTIME/'history-deployment.json').write_text(json.dumps(deployment));(owned/'allowlist.json').write_text(json.dumps(allow))
  for src,dst in [('resources.json','resources.json'),('manifest.json','manifest.json'),('network-receipt.json','network-receipt.json')]:shutil.copyfile(RUNTIME/src,control/dst)
  env={'DATABASE_URL':rewrite(request['database_url'],allow['postgres']['host']),'REDIS_URL':rewrite(request['redis_url'],allow['redis']['host']),'COMMAND_PUBLIC_KEY':request['command_public_key'],'SECRET_MASTER_KEY':cfg['application']['SECRET_MASTER_KEY'],'SECRET_PROFILE':'encrypted','EXECUTION_ADAPTER':'real','PYTHONPATH':'/app','CONNECTOR_RESOURCES_FILE':'/run/control/resources.json','REAL_DEPLOYMENT_MANIFEST_FILE':'/run/control/manifest.json','REAL_NETWORK_RECEIPT_FILE':'/run/control/network-receipt.json','REAL_NETWORK_LIVE_WITNESS_FILE':'/run/control/parent-witness.json','HISTORY_DEPLOYMENT_FILE':'/run/control/history-deployment.json','HISTORY_NETWORK_RECEIPT_FILE':'/run/control/history-network-receipt.json','HISTORY_NETWORK_WITNESS_FILE':'/run/control/history-witness.json'}
  envfile=owned/'worker.env';envfile.write_text(''.join(k+'='+str(v)+'\n' for k,v in env.items()))
  copy_parent_witness(RUNTIME,control)
  state['worker']=name+'-worker';save(state)
  docker(['run','-d','--name',state['worker'],'--network',name,'--cap-drop','ALL','--read-only','--security-opt','no-new-privileges:true','--ipc','private','--tmpfs','/tmp:rw,noexec,nosuid,size=16m','--mount','type=bind,src='+str(control.resolve())+',dst=/run/control,readonly','--env-file',str(envfile),state['worker_image']])
  state['created'].append(state['worker']);save(state)
  print(json.dumps({'created':True,'containers':state['created'],'schema':state['schema'],'armed':False}))
 elif args.phase=='attest':
  copy_parent_witness(RUNTIME,control)
  state=json.loads(statefile.read_bytes());prepare(SimpleNamespace(container=state['worker'],tools_image=TOOLS,deployment=RUNTIME/'history-deployment.json',resource_id=args.resource_id,allowlist=owned/'allowlist.json',receipt=RUNTIME/'history-network-receipt.json',witness=RUNTIME/'history-witness.json'))
  receipt=json.loads((RUNTIME/'history-network-receipt.json').read_bytes());(RUNTIME/'relay-attestation.json').write_text(json.dumps(receipt['relays']))
  for name in ['history-deployment.json','history-network-receipt.json','history-witness.json']:shutil.copyfile(RUNTIME/name,control/name)
  print(json.dumps({'attested':True,'armed':False,'schema':state['schema']}))
 else:raise ValueError('phase')


if __name__=='__main__':main()
