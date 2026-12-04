"""Real-PG post-dispatch transaction protocol evidence; object observer is fake.

These are historical publication intents, not an authorized real Run. They do
not bypass or qualify the still-closed real incremental publication gates.
"""
from copy import deepcopy
import json
from sqlalchemy import event, func, select

from app.execution import ExecutionRun, ManagedCommand
from app.execution_runtime import TargetOwnership
from app.incremental import VERSION, Watermark, state_view
from app.publication import PublicationIntent, PublishedSnapshot, PublicationService, _sha
from verify_publication_fixtures import fixture_database, ObjectsFixture, seed


def verify(sessions):
    with sessions() as db:
        command = db.scalar(select(ManagedCommand))
    intent_id, before, after = seed(sessions, command)
    contract = {'version': VERSION, 'key': 'a' * 64, 'before': None,
        'binding': {'identity': {'tenant_id': 'tenant', 'project_id': 'project'},
            'primary_key': 'id', 'updated_at': 'updated_at_us'},
        'upper': {'updated_at_us': 1000105, 'primary_key': 1055}}
    with sessions.begin() as db:
        row = db.get(PublicationIntent, intent_id)
        row.inputs = {**row.inputs, 'incremental_contract': contract}
        row.input_sha256 = _sha(row.inputs)
    objects = ObjectsFixture(before)
    publication = PublicationService(sessions, objects)
    assert publication.reconcile(intent_id)['phase'] == 'unknown'
    with sessions() as db:
        assert db.get(Watermark, contract['key']) is None
        assert db.scalar(select(TargetOwnership).where(TargetOwnership.command_id == command.id))
    objects.current = after
    fired = []
    def fail_commit(db):
        if db.get(ExecutionRun, command.run_id).status == 'published':
            fired.append(True)
            raise RuntimeError('fixture publication confirmation commit lost')
    event.listen(sessions, 'before_commit', fail_commit)
    try:
        try:
            publication.reconcile(intent_id)
            raise AssertionError('expected commit failure')
        except RuntimeError as error:
            assert str(error) == 'fixture publication confirmation commit lost'
    finally:
        event.remove(sessions, 'before_commit', fail_commit)
    assert fired
    with sessions() as db:
        assert db.get(Watermark, contract['key']) is None
        assert db.scalar(select(PublishedSnapshot)) is None
        assert db.get(ExecutionRun, command.run_id).status != 'published'
        assert db.get(PublicationIntent, intent_id).phase == 'unknown'
        assert db.scalar(select(TargetOwnership).where(TargetOwnership.command_id == command.id))
    assert publication.reconcile(intent_id)['phase'] == 'confirmed'
    with sessions() as db:
        state = state_view(db.get(Watermark, contract['key']))
        snapshot = db.scalar(select(PublishedSnapshot))
        assert state['revision'] == 1 and state['cursor'] == contract['upper']
        assert state['snapshot_id'] == snapshot.id
        assert state['canonical_source']['physical_identity'] == after['stable']
        assert state['dimension_state'] is None
        assert snapshot.identities['incremental'] == {'contract_version': VERSION,
            'key': contract['key'], 'before': None, 'after': state}
        assert db.get(ExecutionRun, command.run_id).status == 'published'
        assert db.scalar(select(TargetOwnership).where(TargetOwnership.command_id == command.id)) is None
    assert publication.reconcile(intent_id)['phase'] == 'confirmed' and objects.swaps == 0
    with sessions() as db:
        assert state_view(db.get(Watermark, contract['key'])) == state


def verify_stale_cursor(sessions):
    with sessions() as db:
        command = db.scalar(select(ManagedCommand))
    intent_id, before, after = seed(sessions, command)
    contract = {'version': VERSION, 'key': 'b' * 64, 'before': None,
        'binding': {'identity': {'tenant_id': 'tenant', 'project_id': 'project'},
            'primary_key': 'id', 'updated_at': 'updated_at_us'},
        'upper': {'updated_at_us': 1000105, 'primary_key': 1055}}
    with sessions.begin() as db:
        row = db.get(PublicationIntent, intent_id)
        row.inputs = {**row.inputs, 'incremental_contract': contract}
        row.input_sha256 = _sha(row.inputs)
        db.add(Watermark(key=contract['key'], tenant_id='tenant', project_id='project',
            revision=1, binding=contract['binding'], cursor={'updated_at_us': 1000106, 'primary_key': 2},
            canonical_source={'physical_identity': before['stable']},
            dimension_state={'kind': 'reserved_managed_reference', 'identity': 'prior-dimension'},
            snapshot_id='previous-confirmed-snapshot', confirmed_at=db.scalar(select(func.clock_timestamp()))))
    with sessions() as db:
        original = state_view(db.get(Watermark, contract['key']))
    objects = ObjectsFixture(before)
    objects.current = after
    try:
        PublicationService(sessions, objects).reconcile(intent_id)
        raise AssertionError('stale frozen cursor must retain isolation')
    except ValueError as error:
        assert str(error) == 'incremental_watermark_changed'
    with sessions() as db:
        assert state_view(db.get(Watermark, contract['key'])) == original
        assert db.scalar(select(PublishedSnapshot)) is None
        assert db.get(ExecutionRun, command.run_id).status != 'published'
        assert db.get(PublicationIntent, intent_id).phase == 'dispatching'
        assert db.scalar(select(TargetOwnership).where(TargetOwnership.command_id == command.id))
    assert objects.swaps == 0


if __name__ == '__main__':
    with fixture_database() as sessions:
        verify(sessions)
    with fixture_database() as sessions:
        verify_stale_cursor(sessions)
    print(json.dumps({'level': 'real_pg_post_dispatch_protocol_fake_doris_observer', 'real_l2_qualified': False,
        'passed': ['unknown keeps original cursor and ownership',
            'failed PG confirmation commits no watermark/snapshot/run/owner release',
            'confirmed after-state commits all four atomically',
            'snapshot retains matching canonical source and dimension extension state',
            'idempotent reconcile never replays swap or increments cursor again',
            'concurrent newer cursor vetoes stale confirmation and retains full canonical/dimension state plus ownership']}))
