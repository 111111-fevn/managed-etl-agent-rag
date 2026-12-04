# Issue #17 delivery evidence

This page records the #17 business-demo boundary and acceptance evidence. The runner is `scripts/issue17_business_demo.py`; it refuses any database other than disposable `knowledge_t05_test`. Raw HTTP/SSE traces and evaluation reports are written to `docs/verification/evidence/issue17/` when run with the documented path; checkpoints land beside the report so successful mining survives later-stage failure. The tracked fixture is `docs/verification/fixtures/knowledge-refund-week-v1.json` (69 labelled records, 51 fruit-damage targets, 12 other intents, 4 cross-scope records, and 2 customs gap probes; fixed Asia/Shanghai week 2026-11-02 through 2026-11-09).

## A-01–A-09 matrix

| Acceptance | Evidence and boundary |
| --- | --- |
| A-01 identity, organization, buttons | Finance creates distinct users, department tree and roles through HTTP. Detailed identity/JWT/button checks remain in the existing suite; the focused demo is not represented as complete coverage of every sub-bullet. |
| A-02 four-dimensional ACL | Finance checks global, department OR role, personal, empty-ACL, no child inheritance and no implicit admin read across detail/chunks/download. Customer proves independent FAQ ACL and outsider refusal. |
| A-03 import and tasks | Finance HTTP imports reach ready. The optional browser segment imports the same four canonical finance resources (travel/global, sensitive HR OR management, D/private, empty ACL): one via a single-file UI submission and three via the UI batch selection, with task/document/request IDs and ready state recorded. ACL governance is partial: the UI import path does not expose ACL configuration, so matching ACLs are assigned through authenticated HTTP afterwards. The empty-ACL item is checked in manage view; ordinary-read/default-deny remains in finance HTTP evidence. Golden multi-format/OCR and installed-worker evidence is in `docs/verification/evidence/issue17-environment/`. |
| A-04 version/index/real service | Real BGE-M3 (1024 dimensions), PG and mixed retrieval; finance records old/new published versions and download hash. Model/profile/extension and recovery paths are covered by the existing integration suite and environment records. |
| A-05 chat/citations/audit/quality | For the finance flow, assessed questions freeze resource/version/key sentence and record candidate ranks, Recall@5 and citation-source identity correctness. The key sentence is checked in the exact expected published body; it is not asserted to occur in the retrieved chunk. Actual Chat is unavailable: answer correctness, answer support and real Chat usage/latency remain null. Protocol output deliberately does not answer the business question and cannot support a quality claim. |
| A-06 mining and scope | PG and embedding services recovered. The failed 0.82 calibration produced TP=51, FP=3, FN=0 and the 0.89 greedy calibration produced no eligible candidate; both remain recorded as calibration history. The repaired complete-link worker was then exercised against the frozen 69-record fixture at 0.89: one candidate, TP=51, FP=0, FN=0, followed by candidate-bound FAQ publication, exact FAQ retrieval, source revocation independence, and the customs-gap task idempotency/verify/reopen flow. The runner enforces the 51/0/0 matrix before candidate review/publish. The worker sends at most 8 questions per embedding request: batches of 32 exceeded the deployed endpoint's 512-token aggregate request cap (`model_input_too_large`); 8 is endpoint-specific, not a universal provider limit. |
| A-07 multiround/revoke/stream | Finance checks revoked citations, whole-answer history placeholder and follow-up refusal. Mid-stream cancellation/revoke and idempotent terminal ledger remain existing HTTP-suite evidence. Customer gap task, supplement-version verification and reopen belong to A-06, not A-07. |
| A-08 metrics and scope safety | The installed-chain summary is tracked at [`evidence/issue17-environment/installed-smoke.json`](evidence/issue17-environment/installed-smoke.json); its metrics are the clean-install smoke only, not a replacement for the full fixed-clock analytics suite. The integrated analytics implementation and its HTTP/browser evidence remain covered by `docs/verification/analytics-t15.md`. |
| A-09 reproducibility/operations/performance | [`operations.md`](../operations.md) documents soft-delete/raw BYTEA retention, no platform purge executor, backup scope, backlog/lease/UNKNOWN and cost-budget diagnostics. Tracked install/wheel/backup records are in [`evidence/issue17-environment/`](evidence/issue17-environment/). Runner performance records raw exact/semantic-probe/RAG arrays, actual paths, nearest-rank p50/p95, errors, concurrency=1; exact cold means only this FAQ's application locator rows were deleted, exact warm means subsequent locator lookup, and OS/provider caches are not flushed. Semantic/RAG fields are probes and report observed path separately; no target path or real Chat latency is claimed unless observed. The stopped PG/embedding services were restarted without changing unrelated workloads. The accepted business run records actual HTTP timings and path/cache observations; no new performance SLA is claimed. The UI segment records the four canonical finance imports and documents the partial ACL workflow (HTTP assignment after UI import). |

## How to run

Use the project delivery environment and the disposable database only:

```powershell
$env:TEST_DATABASE_URL = '<database.env TEST_DATABASE_URL with database name changed to knowledge_t05_test>'
$env:KNOWLEDGE_TOKENIZER_PATH = '<TOKENIZER_PATH>'
$env:PYTHONPATH = '<worktree>/src;<worktree>/tests'
python scripts/issue17_business_demo.py --flow both --report <repo>/.local/tmp/issues-15-17/issue17-business.json
```

Add `--ui` only when Edge/Playwright and the frontend dependencies are installed. The UI question is a separate live request and is not inserted into the frozen mining week. Do not run the runner against production, review, integration, or delivery databases.

## Calibration history

The frozen records and labels remain unchanged. [`mining-calibration-failures.json`](evidence/issue17/mining-calibration-failures.json) records both failed runs, including the 0.82 false positives and 0.89 fragmentation. These are calibration results, not a held-out quality estimate. Replaying the persisted real BGE matrix identified arrival-order cluster assignment as the cause: pairwise-compatible positive questions were split after some joined an earlier mixed-intent cluster. The accepted run uses standard agglomerative complete-link clustering and the declared 0.89 threshold, achieving TP=51, FP=0 and FN=0 before publication. This result is a frozen-fixture calibration, not held-out model accuracy.

## Final tracked evidence

- [Accepted business/browser summary](evidence/issue17/business-summary.md), [unchanged redacted raw report](evidence/issue17/business-accepted.json), [SHA256/provenance manifest](evidence/issue17/business-manifest.json), [finance screenshot](evidence/issue17/finance-ui.png) and [FAQ screenshot](evidence/issue17/customer-faq-ui.png).
- [Independent install / real services / local OCR evidence](evidence/issue17-environment.md) and [final wheel resource parity](evidence/issue17-environment/wheel-resources.json).
- [Restored database comparison and post-delete API checks](evidence/issue17/restore-final-summary.md), with [full raw comparison](evidence/issue17/restore-final.json).

The final integrated suite passed 128 tests in 448.67 seconds; Vue type checking and Vite build passed. Standards and Spec reviews found no remaining confirmed issue after the final runner corrections. The accepted report retains its historical baseline and dirty-tree flag; its manifest pins the exact runner content.

The measured boundary remains explicit: missing real Chat configuration means no generated-answer correctness/support, real Chat usage/cost or real Chat latency claim; two finance retrieval samples are not a general quality estimate. The latency sample uses concurrency one and application-locator cold/warm, not OS/provider/process cold starts. ACL configuration after UI import uses HTTP. Backup recovery enforces public API denial after deletion and retains raw data according to the documented soft-delete policy.
