"""Finite technical repair: the deterministic validator never delegates business authority.

The caller persists each returned state in the workflow checkpoint transaction. An
attempt is charged before calling the provider; crashes are handled by the caller's
reservation checkpoint, so reloading a workflow cannot replenish the two attempts.
"""
from copy import deepcopy
import math

def _typed_json(value):
    if value is None or isinstance(value, (str, bool, int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError('non_finite_json_number')
        return {'type': type(value).__name__, 'value': value}
    if isinstance(value, list):
        return {'type': 'list', 'value': [_typed_json(item) for item in value]}
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ValueError('non_string_json_key')
        return {'type': 'dict', 'value': {key: _typed_json(value[key]) for key in sorted(value)}}
    raise ValueError('non_json_value')

from .design_context import conversation_history, record_questions
from .knowledge_contract import sanitize_knowledge_citations, tag_fingerprints

MAX_REPAIRS = 2
PROTECTED = ('version', 'mode', 'source', 'target', 'budget', 'tools', 'quality',
             'cleaning', 'filters', 'allow_empty', 'incremental')
DEFAULTS = {'version': 'etl-plan-v1', 'mode': 'bounded_full', 'quality': [],
            'cleaning': [], 'filters': [], 'allow_empty': False}
SAFE_GATES = {'syntax', 'resources', 'tools', 'budget', 'mapping', 'schema', 'quality',
              'real_transport_contract', 'incremental'}


def _protected_changes(before, after):
    changed = [key for key in PROTECTED if _typed_json(before.get(key, DEFAULTS.get(key))) != _typed_json(after.get(key, DEFAULTS.get(key)))]
    def pairs(raw):
        mappings = raw.get('mappings', [])
        if not isinstance(mappings, list) or any(not isinstance(item, dict) for item in mappings):
            return None
        return sorted((str(item.get('source')), str(item.get('target'))) for item in mappings)
    if pairs(before) != pairs(after):
        changed.append('mappings')
    return changed


def _context_plan(raw):
    """Schema-shaped projection; raw extra fields never re-enter model context."""
    projected = {key: deepcopy(raw[key]) for key in ('version', 'mode', 'allow_empty') if key in raw and isinstance(raw[key], (str, bool))}
    shapes = {'source': ('connection_id', 'profile_id', 'table'), 'target': ('connection_id', 'profile_id', 'table'),
              'budget': ('max_rows', 'max_bytes', 'max_seconds', 'max_reject_ratio', 'max_amplification')}
    arrays = {'mappings': ('source', 'target', 'operation'), 'quality': ('kind', 'field', 'minimum', 'maximum'),
              'filters': ('field', 'equals'), 'cleaning': ('kind', 'field')}
    def fields(item, names):
        return {key: value for key, value in item.items() if key in names and isinstance(value, (str, int, float, bool, type(None)))}
    for key, names in shapes.items():
        if isinstance(raw.get(key), dict):
            projected[key] = fields(raw[key], names)
    if isinstance(raw.get('incremental'), dict):
        incremental = raw['incremental']
        projected['incremental'] = fields(incremental, ('updated_at', 'encoding', 'lookback_us'))
        if isinstance(incremental.get('upper'), dict):
            projected['incremental']['upper'] = fields(incremental['upper'], ('updated_at_us', 'primary_key'))
    for key, names in arrays.items():
        if isinstance(raw.get(key), list):
            projected[key] = [fields(item, names) for item in raw[key] if isinstance(item, dict)]
    if isinstance(raw.get('tools'), list):
        projected['tools'] = [item for item in raw['tools'] if item in ('mysql.read', 'doris.write')]
    return projected


def repair_once(state, provider, assess, metadata, *, reserved=False, knowledge_refs=None, knowledge_fingerprints=None):
    """Return a new state after at most one model call and one full assessment.

    reserved=True means the HTTP coordinator already durably charged this attempt.
    No raw validation message is sent back to the model. Protected proposals are
    reviewed for evidence but never replace the authorized plan.
    """
    result = deepcopy(state)
    count = state.get('repair_count', 0)
    if (not reserved and count >= MAX_REPAIRS) or (reserved and count > MAX_REPAIRS):
        return {**result, 'status': 'repair_exhausted', 'failure': {'code': 'repair_limit'}}
    if state.get('status') not in ('blocked', 'repairing'):
        return result
    count = count if reserved else count + 1
    result['repair_count'] = count
    before = deepcopy(state.get('plan') or {})
    failed = [item['gate'] for item in (state.get('assessment') or {}).get('gates', [])
              if not item.get('passed') and item.get('gate') in SAFE_GATES]
    tagged_citations = tag_fingerprints(knowledge_fingerprints, phase='repair', round_number=count) if knowledge_fingerprints else []
    if tagged_citations:
        result['knowledge_citations'] = [*sanitize_knowledge_citations(state.get('knowledge_citations', [])), *tagged_citations]
    record = {'attempt': count, 'before': before, 'before_failed_gates': failed, 'after': None,
              'assessment': None, 'outcome': None, 'profile_id': state.get('profile_id'),
              'model_source': deepcopy(state.get('model_source'))}
    if tagged_citations:
        record['knowledge_citations'] = tagged_citations
    history = [item for item in state.get('repair_history', [])
               if not (item.get('attempt') == count and item.get('outcome') == 'repairing')]
    result['repair_history'] = history
    try:
        context = {'purpose': 'technical_repair', 'requirement': state.get('requirement', ''),
            'answers': state.get('answers', []), 'conversation_history': conversation_history(state), 'metadata': metadata, 'plan': _context_plan(before),
            'failed_gates': failed, 'attempt': count,
            'constraints': 'Do not change resources, budgets, mappings, filters, cleaning, quality rules or incremental configuration. Ask questions for business uncertainty.'}
        if knowledge_refs:
            context['knowledge_references'] = knowledge_refs
        proposal = provider.propose(context)
        questions = proposal.questions if hasattr(proposal, 'questions') else proposal.get('questions', [])
        after = proposal.plan if hasattr(proposal, 'plan') else proposal.get('plan')
        if questions:
            result.update(status='human_required', questions=questions, failure={'code': 'business_clarification'})
        elif not isinstance(after, dict):
            result.update(status='failed', failure={'code': 'model_output_invalid'})
        else:
            # Every proposed plan goes through the full validator, including rejected changes.
            assessment = assess(after)
            record.update(after=deepcopy(after), assessment=assessment)
            changed = _protected_changes(before, after)
            if changed:
                result.update(status='human_required', questions=['请人工确认受保护的业务配置变化：' + '、'.join(changed)],
                              failure={'code': 'protected_change', 'fields': changed})
            else:
                result.update(plan=deepcopy(after), assessment=assessment, questions=[], failure=None,
                    status='ready' if assessment['passed'] else ('repair_exhausted' if count >= MAX_REPAIRS else 'blocked'))
        if result.get('questions'):
            result['conversation_history'] = record_questions(state, result['questions'])
    except Exception as error:
        # Never persist provider HTTP bodies, exception strings, endpoint or credentials.
        allowed = {'model_not_configured', 'model_unavailable', 'model_output_invalid'}
        code = getattr(error, 'code', None)
        result.update(status='failed', failure={'code': code if code in allowed else 'model_unavailable'})
    if result['status'] == 'repair_exhausted':
        result['failure'] = {'code': 'repair_limit'}
    record['outcome'] = result['status']
    if result.get('failure'):
        record['failure'] = result['failure']
    history.append(record)
    return result
