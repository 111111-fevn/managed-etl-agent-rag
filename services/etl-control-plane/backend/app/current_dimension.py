"""Current-user projection on one approved MySQL resource; no business rows in PG."""
from copy import deepcopy

from .connector_probe import identifier


def projection_schema(plan, source, tables):
    config = plan.get('current_dimension')
    if not config:
        return source
    from .studio_plan import column_type
    if plan.get('mode') != 'bounded_incremental':
        raise ValueError('current_dimension_requires_incremental')
    dimension = next((table for table in tables if table['name'] == config['table']), None)
    if dimension is None or dimension['name'] == source['name']:
        raise ValueError('current_dimension_table_missing')
    columns = {c['name']: c for c in dimension['columns']}
    orders = {c['name']: c for c in source['columns']}
    primary = [c['name'] for c in columns.values() if c.get('key') == 'PRI']
    key, updated, foreign = config['primary_key'], config['updated_at'], config['foreign_key']
    key_type = column_type(columns[key]['type']) if key in columns else None
    foreign_type = column_type(orders[foreign]['type']) if foreign in orders else None
    if primary != [key] or columns[key]['nullable'] or not key_type or key_type[0] != 'integer':
        raise ValueError('current_dimension_integer_primary_key_required')
    if not foreign_type or foreign_type[0] != 'integer':
        raise ValueError('current_dimension_integer_foreign_key_required')
    if updated not in columns or columns[updated]['type'].lower() != 'bigint' or columns[updated]['nullable']:
        raise ValueError('current_dimension_epoch_us_required')
    aliases = [m['target'] for m in config['mappings']]
    if len(set(aliases)) != len(aliases) or set(aliases) & set(orders):
        raise ValueError('current_dimension_alias_collision')
    result = deepcopy(source)
    for mapping in config['mappings']:
        if mapping['source'] not in columns:
            raise ValueError('current_dimension_field_missing')
        result['columns'].append({**columns[mapping['source']], 'name': mapping['target'], 'nullable': True, 'key': ''})
    return result


def freeze_dimension(plan, tables, before):
    config = plan.get('current_dimension')
    if not config:
        return None
    old = before['dimension_state'] if before else None
    binding = {key: deepcopy(config[key]) for key in ('table', 'primary_key', 'foreign_key', 'updated_at', 'mappings')}
    if old and old['binding'] != binding:
        raise ValueError('current_dimension_binding_changed')
    if old and tuple(config['upper'][k] for k in ('updated_at_us', 'primary_key')) < tuple(old['cursor'][k] for k in ('updated_at_us', 'primary_key')):
        raise ValueError('current_dimension_upper_before_confirmed')
    return {'semantics': 'current_user_not_order_time_as_of', 'binding': binding,
        'schema': next(table for table in tables if table['name'] == config['table']),
        'upper': deepcopy(config['upper']), 'lookback_us': config['lookback_us'],
        'lower_updated_at_us': max(0, (old['cursor']['updated_at_us'] if old else 0) - config['lookback_us']),
        'affected_scope': 'all_orders_of_changed_users_plus_bounded_order_delta',
        'missing_user': 'left_join_null_subject_to_quality', 'deletions': 'unsupported'}


def _range(alias, timestamp, primary, lower, upper):
    timestamp, primary = alias + '.' + identifier(timestamp), alias + '.' + identifier(primary)
    return (timestamp + '>=' + str(lower) + ' AND (' + timestamp + '<' + str(upper['updated_at_us']) +
        ' OR (' + timestamp + '=' + str(upper['updated_at_us']) + ' AND ' + primary + '<=' + str(upper['primary_key']) + '))')


def source_query(database, table, selected, contract):
    """Changed users refresh historical orders even when the order cursor is unchanged."""
    dimension, order = contract['dimension'], contract['binding']
    binding = dimension['binding']
    mapped = {m['target']: m['source'] for m in binding['mappings']}
    fields = [('u.' + identifier(mapped[name]) if name in mapped else 'o.' + identifier(name)) + ' AS ' + identifier(name) for name in selected]
    order_range = _range('o', order['updated_at'], order['primary_key'], contract['lower_updated_at_us'], contract['upper'])
    user_range = _range('u', binding['updated_at'], binding['primary_key'], dimension['lower_updated_at_us'], dimension['upper'])
    # Do not admit orders beyond the frozen order upper boundary via the user arm.
    upper_order = _range('o', order['updated_at'], order['primary_key'], 0, contract['upper'])
    return ('SELECT ' + ','.join(fields) + ' FROM ' + identifier(database) + '.' + identifier(table) + ' o LEFT JOIN ' +
        identifier(database) + '.' + identifier(binding['table']) + ' u ON o.' + identifier(binding['foreign_key']) +
        '=u.' + identifier(binding['primary_key']) + ' WHERE (' + order_range + ') OR ((' + user_range + ') AND (' + upper_order + '))' +
        ' ORDER BY o.' + identifier(order['updated_at']) + ',o.' + identifier(order['primary_key']))
