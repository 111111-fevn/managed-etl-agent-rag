"""Persist safe whole-source failures without inventing raw record counts."""
import hashlib
import json

from .quality_runtime import QualityRun


def persist_parse_failure(db, run_id, asset, diagnostic):
    contract = {'version': 'source-parse-failure-v1', 'source': asset}
    digest = hashlib.sha256(json.dumps(contract, sort_keys=True, separators=(',', ':'),
                                      ensure_ascii=False).encode()).hexdigest()
    source = {'source_read': None, 'parsed': None, 'complete': False,
              'source_ref': diagnostic['source_ref'], 'diagnostic': diagnostic}
    report = {'run_id': run_id, 'contract_sha256': digest, **source,
        'evaluated': 0, 'valid': 0, 'rejected': 0, 'final_written': {'valid': 0, 'rejected': 0},
        'rule_hits': {}, 'publication_veto': True, 'reasons': ['source_parse_failure'],
        'real_l2_qualified': False}
    row = db.get(QualityRun, run_id)
    if row is None:
        row = QualityRun(run_id=run_id, contract=contract, contract_sha256=digest)
        db.add(row)
    report['contract_sha256'] = row.contract_sha256
    row.source_facts, row.failures = source, ['source_parse_failure']
    row.finalized, row.report = True, report
    return report
