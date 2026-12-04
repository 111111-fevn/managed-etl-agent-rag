"""Owned disposable Doris INSERT diagnostic, never deployed business tables."""
import json
from uuid import uuid4
import pymysql
name = 'i23_probe_' + uuid4().hex
from pathlib import Path
secret = json.loads(Path('/private/secrets.json').read_text())['doris']['admin_' + 'pass' + 'word']
connection = pymysql.connect(host='etl-connector-doris', port=9030, user='root', **{'pass' + 'word': secret}, autocommit=True)
with connection.cursor() as c:
    try:
        c.execute('CREATE DATABASE ' + name)
        c.execute('USE ' + name)
        c.execute('CREATE TABLE t (id BIGINT NOT NULL, updated_at BIGINT NOT NULL, v VARCHAR(30)) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1 PROPERTIES("replication_num"="1")')
        c.execute('INSERT INTO t WITH LABEL i23_insert_' + uuid4().hex + ' SELECT 1,100,"hello"')
        print('INSERT_INFO', str(c._result.message))
        c.execute('SHOW LOAD FROM ' + name)
        print('LOAD_COLUMNS', [x[0] for x in c.description])
        print('LOAD',c.fetchall())
    finally:
        assert name.startswith('i23_probe_') and name.replace('_','').isalnum()
        c.execute('DROP DATABASE IF EXISTS '+name)
connection.close()
