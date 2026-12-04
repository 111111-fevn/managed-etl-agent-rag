# Accepted issue17 business and browser run

The unchanged raw report is [business-accepted.json](business-accepted.json); its SHA256, exact runner SHA256 and regression result are in [business-manifest.json](business-manifest.json). The run used commit `78a3961799f6daf2e7595da241af685b02f1e56e` with the recorded uncommitted runner corrections. Those corrections are included in the final delivery commit; the raw baseline is not rewritten retrospectively.

## Environment and evidence boundary

PostgreSQL 17.11 with vector 0.8.6 / pg_search 0.26.4 and real BGE-M3 1024-dimensional embeddings were used. The hardware is Intel i7-12700H (14 cores / 20 logical), approximately 15.63 GiB host memory, Windows 11 x64 and Docker 29.6.1. Independent installed-package/OCR/source-copy records are linked from [the environment evidence](../issue17-environment.md).

Chat used the explicitly labelled protocol fixture. It deliberately emits unrelated AX-100 text; generated-answer correctness, answer support, real Chat cost and real Chat latency are **null / unavailable**. FAQ direct answers are real stored standard answers and do not call Chat. No protocol response is presented as real model quality.

The report has 192 trace records: **167 HTTP records and 25 decoded SSE records**. These are diagnostic records, not visits/PV. The frozen 69 seeded fixture rows are separately labelled and never represented as real UI visits.

## Outcomes

- Frozen fixture SHA256: `a3e5b8032d4115f4567b237196ae04ce1e394b7ffe715927426374021b2e785f`; Shanghai half-open week `[2026-11-02, 2026-11-09)`. It contains 51 positive fruit-damage questions, 12 other intents, four outside-scope records and two customs-gap probes.
- Both scheduled and manual mining succeeded. At threshold 0.89 and minimum frequency 50, one complete-link candidate contains **TP=51, FP=0, FN=0**. Replay did not inflate frequency. Candidate editing/revision checks and candidate-bound FAQ publication passed. This is calibration on the frozen demonstration set, not an independent held-out accuracy estimate. Earlier failures remain in [calibration history](mining-calibration-failures.json).
- Finance HTTP verifies global/department/role/personal/default-deny ACL, direct detail/chunks/download rejection, no child inheritance, no implicit admin read, revoked citation/history/follow-up, version replacement and original download equality. The two frozen resource tests each achieve Recall@5=1; aggregate resource Recall@5 is **2/2**. Expected key sentences are present in the published source bodies. Retrieved supporting-sentence coverage is unmeasured.
- Strict expected-resource citation precision is **1/1** and **1/2** for the two questions (aggregate **2/3**, not 100%): the second result also cites an authorized global travel document. This reports source identity, not whether the protocol fixture's generated answer is supported. Answer-support evaluation remains null.
- Customer checks FAQ independent ACL, outsider refusal after authorized warming, continued FAQ access after source ACL withdrawal, customs insufficiency, idempotent task creation, assigned owner, supplement-version verification and reopen after withdrawal. Technical-failure exclusion and FAQ edit/disable/delete/cache lifecycle cases are covered by the existing passing HTTP suite.
- Browser imports the four canonical finance resources via one single-file submission plus a three-file batch. All four tasks reach ready and remain visible in the authorized manage view. ACL assignment uses authenticated HTTP after upload because this import UI does not expose ACL configuration; this is an explicit partial UI governance flow.
- The finance browser completes streaming protocol rendering and opens a travel citation whose source contains 680. Both the original HTTP scenario (later updated to 720) and new UI-imported resources coexist; the runner checks the appropriate visible citation instead of assuming title uniqueness.
- A separate new browser conversation submits the canonical customer question outside the frozen week and displays a real `faq_exact` standard answer and typed FAQ citation. HTTP request ID: `d3295d42-3898-496f-a5ad-b910d3b201ed`. The displayed logical turn ID can differ from the transport request ID.

[Finance UI screenshot](finance-ui.png) · [Customer FAQ screenshot](customer-faq-ui.png)

## Measured HTTP latency

Concurrency is one, 16 total probes, no observed errors. Values include the HTTP/SSE completion time. Percentiles use nearest rank; these tiny samples do not establish a production SLA.

| Observed path / cache state | n | p50 seconds | p95 seconds |
| --- | ---: | ---: | ---: |
| `faq_exact`, application locator removed | 1 | 0.734 | 0.734 |
| `faq_exact`, locator warm, all cache hits | 5 | 0.657 | 0.688 |
| `faq_semantic`, all observed semantic | 5 | 1.703 | 1.906 |
| `retrieval`, protocol Chat fixture | 5 | 2.937 | 3.282 |

Only the exact FAQ locator was explicitly cleared. Semantic/RAG series retain first/subsequent observations in raw arrays; OS/provider/process-cold measurements were not performed. RAG latency includes protocol Chat and cannot estimate a real provider. These omissions are explicit rather than relabelled as real cold-start measurements.

## Delivery verification

The final integrated regression passed **128 tests in 448.67 seconds**. Vue type checking/Vite build passed. The final wheel contains all 203 Python/SQL resources, including 23 SQL files, byte-identical to source, and was reinstalled into the clean CPython 3.12.8 environment; see [wheel evidence](../issue17-environment/wheel-resources.json).

Restore verification compared all 74 tables / 578 fields / 81 rows before writes, validated original download bytes, and checked API denial/history replacement after deletion without changing the source database. See [restore summary](restore-final-summary.md) and [full restore evidence](restore-final.json). Public denial is not physical erasure; retained raw data and cleanup limitations are documented in [operations](../../../operations.md).
