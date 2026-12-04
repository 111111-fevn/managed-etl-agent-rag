"""Download/verify optional source artifacts into an isolated staging directory.

Does not install jars, change shared services or claim L2 qualification.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from app.real_engine import SOURCE_ARTIFACTS

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--output', type=Path, required=True)
parser.add_argument('--repository', default='https://maven.aliyun.com/repository/central')
args = parser.parse_args()
args.output.mkdir(parents=True, exist_ok=True)
paths = {'postgresql': 'org/postgresql/postgresql/42.7.7/',
         'csv': 'org/apache/seatunnel/connector-file-local/2.3.12/'}
for kind, pin in SOURCE_ARTIFACTS.items():
    destination = args.output / pin['artifact']
    data = destination.read_bytes() if destination.exists() else urllib.request.urlopen(
        args.repository.rstrip('/') + '/' + paths[kind] + pin['artifact'], timeout=60).read()
    if any(hashlib.new(algorithm, data).hexdigest() != pin[algorithm] for algorithm in ('sha1', 'sha256')):
        raise SystemExit('artifact_digest_mismatch: ' + pin['artifact'])
    if not destination.exists():
        destination.write_bytes(data)
print(json.dumps({'source_artifacts': SOURCE_ARTIFACTS, 'installed': False, 'l2_executed': False}, indent=2))
