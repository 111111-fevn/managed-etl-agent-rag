"""Bounded managed CSV preprocessing; SeaTunnel owns the subsequent file scan.

Only Worker calls stage_csv. Original bytes are fully verified before any
record is materialized. The private shared directory is deployment-owned and
must be mounted read-only into the isolated engine; it is never served by HTTP.
"""
import csv
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

from .csv_probe import SourceParseFailure, inspect_csv
from .csv_storage import read_stored_csv

RECORD_ID = '__etl_csv_record'


def _paths(resource, tenant_id, project_id, command_id):
    root = Path(resource['execution_root']).resolve()
    path = (root / tenant_id / project_id / (command_id + '.jsonl')).resolve()
    if not path.is_relative_to(root):
        raise ValueError('csv_execution_path_invalid')
    engine = PurePosixPath(resource['engine_execution_root']) / tenant_id / project_id / (command_id + '.jsonl')
    if not engine.is_absolute():
        raise ValueError('csv_engine_execution_root_required')
    return path, str(engine)


def stage_csv(resource, asset, tenant_id, project_id, command_id):
    frozen = asset['managed_file']
    connection = SimpleNamespace(tenant_id=tenant_id, project_id=project_id,
        storage_id=frozen['storage_id'], source_bytes=frozen['bytes'], source_sha256=frozen['sha256'])
    data = read_stored_csv(resource, connection)
    profile = inspect_csv(data, frozen['source_ref'])
    if RECORD_ID in [column['name'] for column in profile['tables'][0]['columns']]:
        raise SourceParseFailure(frozen['source_ref'], 1, 1, '表头占用了受管记录标识字段')
    # The strict parser above has already validated quoting, widths and UTF-8.
    rows = csv.DictReader(io.StringIO(data.decode('utf-8-sig'), newline=''), strict=True)
    body = ''.join(json.dumps({RECORD_ID: ordinal, **{key: (value if value != '' else None)
        for key, value in row.items()}}, ensure_ascii=False, separators=(',', ':')) + '\n'
        for ordinal, row in enumerate(rows, 1)).encode('utf-8')
    # An empty JSONL file is not an engine-qualified empty input.
    if not body:
        raise SourceParseFailure(frozen['source_ref'], 1, 1, '空文件尚未验证引擎完整读取语义')
    path, engine_path = _paths(resource, tenant_id, project_id, command_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open('wb') as output:
        os.chmod(path, 0o600)
        output.write(body)
    return {'engine_path': engine_path, 'sha256': hashlib.sha256(body).hexdigest(),
            'source_ref': frozen['source_ref'], 'source_sha256': frozen['sha256'],
            'records': profile['tables'][0]['approx_rows']}


def cleanup_csv(resource, tenant_id, project_id, command_id):
    """Only call after an engine terminal proof or before submission reservation."""
    path, _ = _paths(resource, tenant_id, project_id, command_id)
    path.unlink(missing_ok=True)
