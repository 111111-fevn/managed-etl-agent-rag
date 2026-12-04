"""Apply current operational scope before aggregation, then all dependency ACLs before text."""
from ..audit import _load_scope, _scope_clause, _auditor_readable
from ..chat.identity import from_row


def scope(db, actor):
    return _scope_clause(*_load_scope(db, actor.id))


def readable_fact(db, actor, request_id, fact):
    return readable_facts(db, actor, [{'request_id': request_id, 'fact': fact}]).get(request_id)


def readable_facts(db, actor, rows):
    # A missing or superseded snapshot is unknown, not an empty set. Never expose
    # stale question text while a changed dependency waits for async projection.
    if not rows:
        return {}
    request_ids = [row['request_id'] for row in rows]
    turns_by_id = {
        item['request_id']: item
        for item in db.execute(
            'SELECT request_id,evidence_complete,evidence_count FROM chat_turns WHERE request_id=ANY(%s::text[])',
            (request_ids,),
        ).fetchall()
    }
    live_by_id: dict[str, list[tuple[str, bool]]] = {rid: [] for rid in request_ids}
    for item in db.execute(
        'SELECT request_id,identity_key,displayed FROM chat_used_evidence '
        'WHERE request_id=ANY(%s::text[]) ORDER BY request_id,identity_key',
        (request_ids,),
    ).fetchall():
        if item['request_id'] in live_by_id:
            live_by_id[item['request_id']].append((item['identity_key'], item['displayed']))
    valid_entries: dict[str, list[tuple[str, dict]]] = {}
    all_entries: list[tuple[str, dict]] = []
    for row in rows:
        request_id = row['request_id']
        fact = row['fact']
        evidence = fact['evidence']
        current = turns_by_id.get(request_id)
        live_keys = live_by_id.get(request_id, [])
        projected_keys = sorted((item['identity_key'], item['displayed']) for item in evidence)
        if (not current or not current['evidence_complete'] or current['evidence_count'] != len(live_keys)
                or live_keys != projected_keys or not fact['evidence_complete']
                or fact['evidence_count'] != len(evidence)):
            continue
        entries = [(from_row(item).key, item) for item in evidence if item['kind'] in ('document', 'faq')]
        if len(entries) != len(evidence):
            continue
        valid_entries[request_id] = entries
        all_entries.extend(entries)
    if not valid_entries:
        return {}
    readable, titles = _auditor_readable(db, actor, all_entries)
    return {
        request_id: {key: titles[key] for key, _ in entries}
        for request_id, entries in valid_entries.items()
        if all(key in readable for key, _ in entries)
    }
