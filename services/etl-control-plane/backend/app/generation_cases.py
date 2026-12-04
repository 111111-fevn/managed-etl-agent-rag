"""Versioned generation inputs. Bindings select real assets, never model answers."""
from copy import deepcopy
import json

from .connector_policy import fingerprint
from .studio_plan import Budget

DATASET_VERSION = 'generation-v1.0.0'
# Each variant has distinct expected business choices. The first mapped text field
# is an explicit fixture parameter, frozen together with the Profile fingerprints.
VARIANTS = (
    ('direct', '完整字段直接映射'),
    ('required', '所有输出字段非空'),
    ('trim', '文本字段去空白'),
    ('filter', '拒绝指定文本值'),
    ('quality', '清洗与非空规则组合'),
    ('budget', '收紧读取和时长预算'),
    ('empty', '显式允许空结果'),
)
CASES = tuple({'id': f'{kind}-{index + 1:02d}', 'source_kind': kind,
               'variant': variant, 'title': title}
              for kind in ('mysql', 'postgresql', 'csv')
              for index, (variant, title) in enumerate(VARIANTS[:6 if kind == 'csv' else 7]))
DATASET_SHA256 = fingerprint({'version': DATASET_VERSION, 'cases': CASES})


def dataset_view():
    return {'version': DATASET_VERSION, 'sha256': DATASET_SHA256, 'denominator': len(CASES),
            'max_repairs': 2, 'target_accuracy': 0.9, 'cases': list(CASES),
            'binding_contract': '每类源绑定真实源/目标Profile、完整目标字段映射和一个非主键文本目标字段；绑定及逐例预期在创建报告时冻结。',
            'scope': '仅评价生成与确定性门禁、映射及业务语义；不触发执行，不代表搬运L2通过。'}


def expected_plan(case, binding):
    budget = Budget().model_dump()
    if case['variant'] == 'budget':
        budget.update(max_rows=1000, max_seconds=60, max_bytes=1048576)
    plan = {'version': 'etl-plan-v1', 'mode': 'bounded_full', 'allow_empty': case['variant'] == 'empty',
            'source': deepcopy(binding['source']), 'target': deepcopy(binding['target']),
            'mappings': deepcopy(binding['mappings']), 'quality': [], 'cleaning': [], 'filters': [],
            'budget': budget, 'tools': [case['source_kind'] + '.read', 'doris.write']}
    if case['variant'] in ('required', 'quality'):
        plan['quality'] = [{'kind': 'not_null', 'field': item['target']} for item in binding['mappings']]
    else:
        plan['quality'] = deepcopy(binding['base_quality'])
    if case['variant'] in ('trim', 'quality'):
        plan['cleaning'] = [{'kind': 'trim', 'field': binding['text_field']}]
    if case['variant'] == 'filter':
        source_field = next(item['source'] for item in binding['mappings'] if item['target'] == binding['text_field'])
        plan['filters'] = [{'field': source_field, 'equals': 'BENCHMARK_REJECT'}]
    return plan


def requirement(case, plan):
    # This is the fixed synthetic business input, not an answer sent to a model.
    # Spell out choices in prose and field pairs; the provider must produce EtlPlan.
    text = (f"本例为{case['title']}。创建有界全量（bounded_full）集成。源资产为 "
            + json.dumps(plan['source'], ensure_ascii=False) + '；目标资产为 '
            + json.dumps(plan['target'], ensure_ascii=False) + '。只按以下源字段→目标字段逐一直接复制原值：'
            + json.dumps([[item['source'], item['target']] for item in plan['mappings']], ensure_ascii=False)
            + '。仅使用工具 ' + '、'.join(plan['tools'])
            + '。质量规则只采用 ' + json.dumps(plan['quality'], ensure_ascii=False)
            + '；清洗只采用 ' + json.dumps(plan['cleaning'], ensure_ascii=False)
            + '；过滤条件表示命中即拒绝，条件只采用 ' + json.dumps(plan['filters'], ensure_ascii=False)
            + '。预算为 ' + json.dumps(plan['budget'])
            + ('。明确允许空结果发布。' if plan['allow_empty'] else '。不允许空结果发布。')
            + '不做增量，不新增其他映射、规则、清洗或过滤。请按已明确的业务选择生成计划。')
    return text
