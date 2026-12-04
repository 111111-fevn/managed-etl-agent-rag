"""Refresh parent/history proofs in a safe control mount, then arm the inert worker."""
import argparse,sys,json,time,os,hashlib,math
from pathlib import Path
from datetime import datetime,timezone
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'scripts'),str(ROOT/'backend')]
from watch_history_network_witness import start_reader,stop_reader,once
from history_probe_session import RuntimeWriterLock
from app.history_network import static_receipt,verify_history_network
from app.real_network import verify_live_network
from evidence_file import copy_atomic, atomic_replace
def main():
 parser=argparse.ArgumentParser(description=__doc__)
 parser.add_argument('--environment',type=Path,required=True)
 parser.add_argument('--resource-id',default='l2-target')
 parser.add_argument('--parent-witness',type=Path)
 parser.add_argument('--duration-seconds',type=float,help='Stop normally after this positive duration; default watches indefinitely')
 args=parser.parse_args()
 if args.duration_seconds is not None and (not math.isfinite(args.duration_seconds) or args.duration_seconds<=0):
  parser.error('--duration-seconds must be a finite positive number')
 runtime=args.environment.resolve().parent
 owned=runtime/'history-owned';control=owned/'control';state=json.loads((owned/'state.json').read_bytes())
 cfg=json.loads((runtime/'environment.json').read_bytes());deployment_raw=(runtime/'history-deployment.json').read_bytes();raw=(runtime/'history-network-receipt.json').read_bytes();entry=json.loads(deployment_raw)['resources'][args.resource_id]
 receipt=static_receipt(entry,raw)
 parent_raw=(runtime/'network-receipt.json').read_bytes();parent_entry=json.loads((runtime/'manifest.json').read_bytes())['resources'][args.resource_id]
 os.environ['REAL_NETWORK_LIVE_WITNESS_FILE']=str(control/'parent-witness.json')
 with RuntimeWriterLock(runtime/'history-witness.json.lock'):
  return watch_owned(receipt,args,runtime,owned,control,state,entry,raw,deployment_raw,parent_entry,parent_raw,copy_atomic)

def watch_owned(receipt,args,runtime,owned,control,state,entry,raw,deployment_raw,parent_entry,parent_raw,copy_atomic):
 armed=False
 reader=start_reader(receipt)
 try:
  started=time.monotonic();next_start=started
  deadline=None if args.duration_seconds is None else started+args.duration_seconds
  while True:
   now=time.monotonic()
   if deadline is not None and now>=deadline:return
   delay=next_start-now
   if delay>0:
    time.sleep(delay if deadline is None else min(delay,max(0,deadline-now)))
   if deadline is not None and time.monotonic()>=deadline:return
   if (runtime/'history-deployment.json').read_bytes()!=deployment_raw or (runtime/'history-network-receipt.json').read_bytes()!=raw:raise ValueError('owned_history_deployment_changed')
   parent_path=args.parent_witness or runtime/'witness.json'
   copy_atomic(parent_path,control/'parent-witness.json')
   verify_live_network(parent_entry,parent_raw,witness_file=str(control/'parent-witness.json'))
   once(entry,raw,runtime/'history-witness.json',reader)
   copy_atomic(runtime/'history-witness.json',control/'history-witness.json')
   verify_history_network(entry,raw,witness_path=str(control/'history-witness.json'))
   if not armed:
    (control/'armed').write_text('schema and both live network proofs qualified')
    marker={'format':'history-worker-armed/v1','schema':state['schema'],'command_public_key_sha256':hashlib.sha256(state['command_public_key'].encode()).hexdigest(),'worker':state['worker'],'worker_image':state['worker_image'],'history_network_receipt_sha256':hashlib.sha256(raw).hexdigest(),'armed_at':datetime.now(timezone.utc).isoformat()}
    temporary=runtime/'history-worker-armed.json.tmp'
    temporary.write_text(json.dumps(marker));atomic_replace(temporary,runtime/'history-worker-armed.json');armed=True
    print(json.dumps({'armed':True,'schema':state['schema'],'worker':state['worker']}),flush=True)
   (owned/'watcher-health.json').write_text(json.dumps({'observed_at':datetime.now(timezone.utc).isoformat(),'armed':armed}))
   next_start+=.2
   now=time.monotonic()
   if next_start<now:next_start+=(int((now-next_start)/.2)+1)*.2
 finally:stop_reader(reader)


if __name__=="__main__":main()
