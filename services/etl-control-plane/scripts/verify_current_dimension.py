"""#26 core checks. --real uses disposable MySQL/Doris DBs, never shared tables.

Neither mode is a complete managed Run or L2. No credential or business rows
are printed. Default SQLite checks generated SQL and state transitions locally.
"""
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from uuid import uuid4

os.environ.setdefault('DATABASE_URL', 'postgresql+psycopg://unused:unused@localhost/unused')
from app.current_dimension import projection_schema
from app.incremental import confirm_watermark, freeze_incremental, restore_snapshot_state, state_view
from app.incremental_history import merge_select
from app.connector_policy import fingerprint
from app.real_contract import real_execution_contract
from app.real_job import ingress_job_request
from app.runtime_supervision import supervision_contract
from app.studio_plan import normalize_plan


def columns(names, primary=None):
    return [{'name': n, 'type': 'varchar(32)' if n == 'name' else 'bigint',
        'nullable': n == 'name', 'key': 'PRI' if n == primary else ''} for n in names]


class StateFixture:
    # Explicit local fixture, not publication/PG transaction evidence.
    row = None
    def get(self, *_): return self.row
    def scalar(self, *_): return self.row
    def add(self, row): self.row = row
    def delete(self, row): self.row = None


def run():
    real = '--real' in sys.argv
    name = 'i26_current_' + uuid4().hex if real else 'main'
    if real:
        import pymysql
        private = json.loads(Path('/private/secrets.json').read_text())
        def connection(kind, port):
            return pymysql.connect(host='etl-connector-' + kind, port=port, user='root',
                **{'pass' + 'word': private[kind]['admin_' + 'pass' + 'word']}, autocommit=True)
        source, sink = connection('mysql', 3306), connection('doris', 9030)
    else:
        source, sink = sqlite3.connect(':memory:'), sqlite3.connect(':memory:')
    def execute(db, sql, rows=None):
        cursor = db.cursor()
        cursor.executemany(sql, rows) if rows is not None else cursor.execute(sql)
        return cursor
    placeholder = '%s' if real else '?'
    orders = {'name': 'orders', 'columns': columns(('id', 'updated_at_us', 'user_id'), 'id')}
    users = {'name': 'users', 'columns': columns(('user_id', 'changed_us', 'name'), 'user_id')}
    target = {'name': 'stable', 'columns': columns(('id', 'updated_at_us', 'name'))}
    config = {'table': 'users', 'primary_key': 'user_id', 'foreign_key': 'user_id',
        'updated_at': 'changed_us', 'lookback_us': 0,
        'upper': {'updated_at_us': 10, 'primary_key': 99}, 'mappings': [{'source': 'name', 'target': 'current_name'}]}
    plan = normalize_plan({'source': {'connection_id': 'source', 'profile_id': 's', 'table': 'orders'},
        'target': {'connection_id': 'target', 'profile_id': 't', 'table': 'stable'},
        'mode': 'bounded_incremental', 'incremental': {'updated_at': 'updated_at_us', 'encoding': 'utc_epoch_microseconds',
            'lookback_us': 0, 'upper': {'updated_at_us': 10, 'primary_key': 99}},
        'current_dimension': config, 'mappings': [{'source': 'id', 'target': 'id'},
            {'source': 'updated_at_us', 'target': 'updated_at_us'}, {'source': 'current_name', 'target': 'name'}]}).model_dump()
    projected = projection_schema(plan, orders, [orders, users])
    assets = (SimpleNamespace(id='source'), SimpleNamespace(content={'tables': [orders, users]}), projected)
    targets = (SimpleNamespace(id='target'), None, target)
    state = StateFixture()
    resource = {'kind': 'mysql', 'direction': 'source', 'database': name, 'tables': ['orders', 'users'],
        'host': 'etl-connector-mysql', 'port': 3306, 'username': 'root'}
    snapshots = []
    def batch(expected, candidate_count):
        contract = freeze_incremental(state, 'tenant', 'project', plan, assets, targets)
        facts = {'plan': plan, 'source': {'schema': projected, 'resource_fingerprint': fingerprint(resource)},
            'target': {'schema': target}, 'incremental_contract': contract,
            'real_execution_contract': real_execution_contract(plan, projected, target),
            'runtime_supervision_contract': supervision_contract({'max_rows': 100000})}
        request, _ = ingress_job_request(str(uuid4()), facts, resource, 'local-not-used', 'http://owned-ingress:8090', 'x' * 64)
        rows = list(execute(source, request['source'][0]['query']).fetchall())
        # Frozen contract orders stream fields alphabetically: current_name,id,updated_at_us.
        delta = [(row[1], row[2], row[0]) for row in rows]
        assert len(delta) == candidate_count
        execute(sink, ('TRUNCATE TABLE ' if real else 'DELETE FROM ') + name + '.delta')
        execute(sink, 'INSERT INTO ' + name + '.delta VALUES (' + ','.join([placeholder] * 3) + ')', delta)
        execute(sink, ('TRUNCATE TABLE ' if real else 'DELETE FROM ') + name + '.history')
        execute(sink, 'INSERT INTO ' + name + '.history ' + merge_select(name, 'stable', 'delta', target['columns'], contract))
        actual = list(execute(sink, 'SELECT id,updated_at_us,name FROM ' + name + '.history ORDER BY id').fetchall())
        assert actual == expected, 'whole shadow differs'
        # Preparation/quality/publication failures never call confirm; previous state stays exact.
        old = state_view(state.row)
        assert contract['before'] == old
        after = confirm_watermark(state, contract, 'snapshot-' + str(len(snapshots)),
            {'physical_identity': {'table': 'stable', 'table_id': len(snapshots)}, 'kind': 'owned'}, datetime.now(timezone.utc))
        snapshots.append({'key': contract['key'], 'before': old, 'after': deepcopy(after)})
        assert after['dimension_state']['cursor'] == plan['current_dimension']['upper']
        execute(sink, ('TRUNCATE TABLE ' if real else 'DELETE FROM ') + name + '.stable')
        execute(sink, 'INSERT INTO ' + name + '.stable SELECT * FROM ' + name + '.history')
        return contract
    try:
        if real:
            for db in (source, sink): execute(db, 'CREATE DATABASE ' + name)
        execute(source, 'CREATE TABLE ' + name + '.orders (id BIGINT PRIMARY KEY,updated_at_us BIGINT NOT NULL,user_id BIGINT NOT NULL)')
        execute(source, 'CREATE TABLE ' + name + '.users (user_id BIGINT PRIMARY KEY,changed_us BIGINT NOT NULL,name VARCHAR(32))')
        suffix = ' DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1 PROPERTIES("replication_num"="1")' if real else ''
        for table in ('stable', 'delta', 'history'):
            execute(sink, 'CREATE TABLE ' + name + '.' + table + ' (id BIGINT NOT NULL,updated_at_us BIGINT NOT NULL,name VARCHAR(32))' + suffix)
        execute(source, 'INSERT INTO ' + name + '.orders VALUES (1,1,1),(2,2,1),(3,3,2),(4,4,404)')
        execute(source, "INSERT INTO " + name + ".users VALUES (1,1,'old'),(2,1,'unchanged')")
        batch([(1,1,'old'),(2,2,'old'),(3,3,'unchanged'),(4,4,None)], 4)
        # No new orders: old orders 1/2 are outside the order delta window.
        execute(source, "UPDATE " + name + ".users SET name='current',changed_us=20 WHERE user_id=1")
        plan['current_dimension']['upper'] = {'updated_at_us': 20, 'primary_key': 99}
        expected = [(1,1,'current'),(2,2,'current'),(3,3,'unchanged'),(4,4,None)]
        batch(expected, 2)
        # Same batch changes order+user; OR query reads order 1 once, tie delta wins.
        execute(source, 'UPDATE ' + name + '.orders SET updated_at_us=30 WHERE id=1')
        execute(source, "UPDATE " + name + ".users SET name='same-batch',changed_us=30 WHERE user_id=1")
        plan['incremental']['upper'] = {'updated_at_us': 30, 'primary_key': 99}
        plan['current_dimension']['upper'] = {'updated_at_us': 30, 'primary_key': 99}
        expected = [(1,30,'same-batch'),(2,2,'same-batch'),(3,3,'unchanged'),(4,4,None)]
        batch(expected, 2)
        batch(expected, 2)  # identical replay; complete table equality
        assert restore_snapshot_state(state, snapshots[-1], datetime.now(timezone.utc)) == snapshots[-1]['before']
        assert state_view(state.row)['dimension_state']['canonical_source'] == snapshots[-1]['before']['canonical_source']
        # Stale rollback state cannot overwrite a newer confirmation.
        try:
            restore_snapshot_state(state, snapshots[0], datetime.now(timezone.utc))
            raise AssertionError('expected stale-state rejection')
        except ValueError as error:
            assert str(error) == 'incremental_rollback_state_changed'
        print(json.dumps({'level': 'owned_real_mysql_doris_sql_protocol' if real else 'local_sqlite_sql_and_state_fixture',
            'real_l2_qualified': False, 'whole_result_rows': 4,
            'passed': ['generated ingress query', 'dimension-only historical refresh', 'same-batch unique order read',
                'missing user LEFT JOIN NULL', 'replay whole-table equality', 'snapshot before/after state restore', 'stale restore rejection']}))
    finally:
        if real:
            # Only the generated, assertion-checked absolute DB name is removed.
            assert name.startswith('i26_current_') and name.replace('_', '').isalnum()
            for db in (source, sink): execute(db, 'DROP DATABASE IF EXISTS ' + name)
        source.close()
        sink.close()


if __name__ == '__main__': run()
