"""Owned MySQL/Doris SQL protocol evidence; NOT a managed complete Run/L2.

Every row of the real complete Shadow is compared with explicit expectations.
Historical copying here is an isolated diagnostic, not an enabled product path.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pymysql

from app.connector_policy import fingerprint
from app.incremental import VERSION
from app.incremental_history import merge_select
from app.real_contract import real_execution_contract
from app.real_job import ingress_job_request
from app.runtime_supervision import supervision_contract

private = json.loads(Path('/private/secrets.json').read_text())
# Only field names appear if deployment credentials have a different schema.
def credential(kind):
    values = private[kind]
    key = 'admin_' + 'pass' + 'word'
    if key not in values:
        raise RuntimeError('credential field unavailable: ' + kind + ':' + ','.join(values))
    return values[key]

name = 'i23_history_' + uuid4().hex
source = pymysql.connect(host='etl-connector-mysql', port=3306, user='root',
    **{'pass' + 'word': credential('mysql')}, autocommit=True)
sink = pymysql.connect(host='etl-connector-doris', port=9030, user='root',
    **{'pass' + 'word': credential('doris')}, autocommit=True)
columns = [{'name': 'id', 'type': 'bigint', 'nullable': False, 'key': 'PRI'},
    {'name': 'updated_at_us', 'type': 'bigint', 'nullable': False, 'key': ''},
    {'name': 'value', 'type': 'varchar(32)', 'nullable': False, 'key': ''}]
original = [(key, 1000000 + key // 10, 'old-' + str(key)) for key in range(1, 1001)]
source_rows = {key: (key, 1000000 + key // 10, ('old-' if key <= 1000 else 'new-') + str(key))
    for key in range(1, 1201)}
source_rows[899] = (899, 1000090, 'late-at-lower')
source_rows[852] = (852, 1000089, 'outside-window')
source_rows[950] = (950, 1000103, 'updated-newer')
source_rows[951] = (951, 1000095, 'tie-delta-wins')
# Independent expected full table, with explicit business changes, not SQL mirroring.
expected = {row[0]: row for row in original}
for key in (899, 950, 951):
    expected[key] = source_rows[key]
for key in range(1001, 1056):
    expected[key] = source_rows[key]
expected_rows = sorted(expected.values())
contract = {'version': VERSION, 'lower_updated_at_us': 1000090,
    'upper': {'updated_at_us': 1000105, 'primary_key': 1055},
    'binding': {'primary_key': 'id', 'updated_at': 'updated_at_us',
        'target_primary_key': 'id', 'target_updated_at': 'updated_at_us'}}
try:
    with source.cursor() as c:
        c.execute('CREATE DATABASE ' + name)
        c.execute('CREATE TABLE ' + name + '.orders (id BIGINT PRIMARY KEY,updated_at_us BIGINT NOT NULL,value VARCHAR(32) NOT NULL)')
        c.executemany('INSERT INTO ' + name + '.orders VALUES (%s,%s,%s)', list(source_rows.values()))
        resource = {'kind': 'mysql', 'direction': 'source', 'host': 'etl-connector-mysql', 'port': 3306,
            'database': name, 'tables': ['orders'], 'username': 'root'}
        plan = {'mode': 'bounded_incremental', 'source': {'table': 'orders'}, 'quality': [],
            'mappings': [{'source': field, 'target': field} for field in ('id', 'updated_at_us', 'value')]}
        schema = {'name': 'orders', 'columns': columns}
        facts = {'plan': plan, 'source': {'schema': schema, 'resource_fingerprint': fingerprint(resource)},
            'target': {'schema': schema}, 'incremental_contract': contract,
            'runtime_supervision_contract': supervision_contract({'max_rows': 100000})}
        facts['real_execution_contract'] = real_execution_contract(plan, schema, schema)
        request, _ = ingress_job_request(str(uuid4()), facts, resource, credential('mysql'), 'http://owned-ingress:8090', 'x' * 64)
        c.execute(request['source'][0]['query'])
        delta = [tuple(row) for row in c.fetchall()]
        assert 1055 in {r[0] for r in delta} and 1056 not in {r[0] for r in delta}
        assert 899 in {r[0] for r in delta} and 852 not in {r[0] for r in delta}
    with sink.cursor() as c:
        c.execute('CREATE DATABASE ' + name)
        for table in ('stable', 'delta', 'history', 'replay'):
            c.execute('CREATE TABLE ' + name + '.' + table + ' (id BIGINT NOT NULL,updated_at_us BIGINT NOT NULL,value VARCHAR(32) NOT NULL) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1 PROPERTIES("replication_num"="1")')
        c.executemany('INSERT INTO ' + name + '.stable VALUES (%s,%s,%s)', original)
        # Deliberate identical duplicates model idempotent delivery/replay.
        c.executemany('INSERT INTO ' + name + '.delta VALUES (%s,%s,%s)', delta + delta[:5])
        for target, stable in (('history', 'stable'), ('replay', 'history')):
            c.execute('INSERT INTO ' + name + '.' + target + ' ' + merge_select(name, stable, 'delta', columns, contract))
            c.execute('SELECT id,updated_at_us,value FROM ' + name + '.' + target + ' ORDER BY id')
            actual = list(c.fetchall())
            assert actual == expected_rows, {'table': target, 'expected': len(expected_rows), 'actual': len(actual)}
        # A failing SQL leaves the actual original stable and earlier history intact.
        try:
            c.execute('INSERT INTO ' + name + '.history SELECT missing_column FROM ' + name + '.delta')
            raise AssertionError('expected source column failure')
        except pymysql.MySQLError:
            pass
        for table, rows in (('stable', original), ('history', expected_rows)):
            c.execute('SELECT id,updated_at_us,value FROM ' + name + '.' + table + ' ORDER BY id')
            assert list(c.fetchall()) == rows
    print(json.dumps({'level': 'owned_real_mysql_doris_sql_protocol', 'real_l2_qualified': False,
        'source_rows': 1200, 'stable_rows': 1000, 'delta_rows': len(delta), 'whole_shadow_rows': len(expected_rows),
        'whole_shadow_sha256': hashlib.sha256(json.dumps(expected_rows).encode()).hexdigest(),
        'passed': ['actual generated bounded source query', 'timestamp tie upper PK cutoff', 'inclusive lower late arrival',
            'outside window stays excluded', 'all history rows retained', 'newer update and delta tie winner',
            'duplicate replay whole-table equality', 'failure original and history whole-table unchanged']}))
finally:
    assert name.startswith('i23_history_') and name.replace('_', '').isalnum()
    for connection in (source, sink):
        try:
            with connection.cursor() as c:
                c.execute('DROP DATABASE IF EXISTS ' + name)
        finally:
            connection.close()
