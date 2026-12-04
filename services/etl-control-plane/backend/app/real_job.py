"""Pinned source -> internal ingress job, constructed in Worker memory only.

The request contains credentials and an ingress-only token. Never persist it
in EngineAttempt, evidence or API responses. The engine has no Doris secret.
"""
import re
from urllib.parse import urlsplit

from .connector_policy import fingerprint
from .connector_probe import identifier
from .engine_adapter import job_name
from .real_contract import real_execution_contract
from .real_engine import HTTP_CONNECTOR  # noqa: F401


def ingress_job_request(command_id, facts, source_resource, source_secret, ingress_base_url, ingress_token,
                        *, staged_csv=None):
    kind = source_resource.get('kind')
    if (kind not in ('mysql', 'postgresql', 'csv')
            or fingerprint(source_resource) != facts['source']['resource_fingerprint']):
        raise ValueError('real_source_resource_mismatch')
    table = facts['plan']['source']['table']
    if table not in source_resource['tables'] or facts['source']['schema']['name'] != table:
        raise ValueError('real_source_table_mismatch')
    contract = real_execution_contract(facts['plan'], facts['source']['schema'], facts['target']['schema'])
    if facts.get('real_execution_contract') != contract:
        raise ValueError('real_execution_contract_mismatch')
    maximum = facts['runtime_supervision_contract']['max_rows']
    if type(maximum) is not int or maximum <= 0:
        raise ValueError('real_source_row_budget_invalid')
    parsed = urlsplit(ingress_base_url)
    if (parsed.scheme != 'http' or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment or parsed.path not in ('', '/')
            or not re.fullmatch(r'[a-zA-Z0-9_-]{32,128}', ingress_token)
            or not re.fullmatch(r'[a-zA-Z0-9-]{1,64}', command_id)):
        raise ValueError('real_ingress_route_invalid')
    if kind == 'csv':
        frozen = facts['source']['managed_file']
        if (not staged_csv or staged_csv['source_ref'] != frozen['source_ref']
                or staged_csv['source_sha256'] != frozen['sha256']):
            raise ValueError('csv_staged_source_mismatch')
        from .csv_execution import RECORD_ID
        columns = {column['name']: column for column in facts['source']['schema']['columns']}
        source = {'plugin_name': 'LocalFile', 'plugin_output': 'raw_records',
            'path': staged_csv['engine_path'], 'file_format_type': 'json',
            'read_columns': contract['source_columns'],
            'schema': {'fields': {name: ('bigint' if name == RECORD_ID else 'string')
                                  for name in [RECORD_ID, *columns]}}}
    else:
        host = source_resource['host']
        if not re.fullmatch(r'[a-zA-Z0-9_.-]+', host) or not 1 <= source_resource['port'] <= 65535:
            raise ValueError('real_source_endpoint_invalid')
        bounds = ''
        incremental = facts.get('incremental_contract')
        if facts['plan'].get('mode') == 'bounded_incremental':
            if kind != 'mysql':
                raise ValueError('incremental_source_unverified')
            from .incremental import query_bounds, VERSION
            if not incremental or incremental.get('version') != VERSION:
                raise ValueError('incremental_frozen_bounds_missing')
            bounds = query_bounds(incremental)
        def quoted(name):
            identifier(name)
            return '"' + name + '"' if kind == 'postgresql' else identifier(name)
        namespace = source_resource['schema'] if kind == 'postgresql' else source_resource['database']
        query = ('SELECT ' + ','.join(quoted(name) for name in contract['source_columns']) +
                 ' FROM ' + quoted(namespace) + '.' + quoted(table) + bounds)
        if incremental and incremental.get('dimension'):
            from .current_dimension import source_query
            dimension_table = incremental['dimension']['binding']['table']
            if kind != 'mysql' or dimension_table not in source_resource['tables']:
                raise ValueError('current_dimension_resource_mismatch')
            query = source_query(namespace, table, contract['source_columns'], incremental)
        query += ' LIMIT ' + str(maximum + 1)
        source = {'plugin_name': 'Jdbc', 'plugin_output': 'raw_records',
            'url': 'jdbc:' + ('postgresql' if kind == 'postgresql' else 'mysql') + '://' + host + ':' +
                   str(source_resource['port']) + '/' + source_resource['database'],
            'driver': 'org.postgresql.Driver' if kind == 'postgresql' else 'com.mysql.cj.jdbc.Driver',
            'user': source_resource['username'], 'password': source_secret, 'query': query,
            'table_paths': [namespace + '.' + table], 'connection_check_timeout_sec': 3}
    request = {'env': {'job.mode': 'BATCH', 'parallelism': 1, 'job.name': job_name(command_id), 'job.retry.times': 0},
        'source': [source],
        'sink': [{'plugin_name': 'Http', 'plugin_input': ['raw_records'],
                  'url': ingress_base_url.rstrip('/') + '/ingress/' + command_id,
                  'headers': {'Content-Type': 'application/json', 'x-etl-ingress-token': ingress_token},
                  'array_mode': False, 'batch_size': 1, 'retry': 0, 'connect_timeout_ms': 1500,
                  'socket_timeout_ms': contract['admission']['http_socket_timeout_ms']}]}
    return request, tuple(contract['source_primary_key'])
