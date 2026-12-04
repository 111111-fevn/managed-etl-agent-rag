# Independent environment evidence for #17

Captured 2026-11-15 (Asia/Shanghai). Initial clean-install evidence predates the Docker resource incident; final wheel, business and restored-API checks followed service recovery. Evidence is specific to this run; it is not a performance SLA.

## Wheel and clean install

- Wheel: `knowledge_platform-0.1.0-py3-none-any.whl`
- Final wheel SHA-256: `483acef9fecb2b7791ac9a6f08f63f0c9b924b6954d57fce14a03991443d3b3f`. The earlier installed HTTP chain used the pre-mining-fix wheel; the final wheel was rebuilt, byte-compared and reinstalled into the same clean environment, with installed imports/CLI checked. See [resource parity](issue17-environment/wheel-resources.json).
- Packaged resources compared: 203 Python/SQL files, including 23 SQL files; all matched source.
- Installed package smoke used a fresh CPython 3.12.8 environment and loaded seven key modules from `site-packages`, not the source tree.
- All 17 migrations were present; applying migrations twice was a no-op. PostgreSQL 17.11, `vector` 0.8.6, and `pg_search` 0.26.4 passed readiness.
- Installed HTTP flow passed import, actual BGE indexing, original-byte download equality, FAQ publish/search, exact FAQ SSE without Chat, duplicate visit handling, analytics projection/metrics, and logout.
- Evidence request ID: `f217ef63-a82f-4713-bea3-fa8050f2fafd`.
- Imported document `fc30c0e5-8372-4465-ad0d-2019edcb1780`, task `85b2999a-451b-40f2-acfa-0486968f7c2c`, FAQ `f1526868-f229-4fd5-b2d6-67b6a54433fc`.
- The 158-byte original downloaded byte-for-byte; SHA-256 `1252837023b1c4753fa44de348d451fb628cbdd5a02e78b314339aee7d9790b6`.
- Projected metrics: PV=1, UV=1, accepted=1, completed=1, published documents=1, published FAQs=1, direct FAQ=1, FAQ direct rate=1.0, sufficient=1, evidence coverage=1.0.
- Actual Chat provider credentials were unavailable; Chat generation quality and actual-Chat usage are not verified. This flow explicitly verifies no Chat call on an exact FAQ hit.

## OCR

Clean installed CPU OCR returned exactly: `Refund applications must arrive within seven days.` This matches the expected sentence byte-for-byte at the text level.

## PostgreSQL backup and restore

- Format: PostgreSQL custom dump; 241,059 bytes; SHA-256 `5b785894d80d2ba29f70de173bc1bbd586b6cc10a72fe29ce493992474d70b17`.
- Restored with `pg_restore --exit-on-error` into a newly created unique database, compared recorded counts and original byte hash, then removed the restore database and container temporary dump. The source database was preserved; no production or shared test database was touched.
- Recorded counts matched between source and restore for migrations (17), documents, uploads, versions, import tasks, FAQ/FAQ versions, chat turns/terminal events, visits, analytics turns and pending projection (0); retrieval snapshots and members were 2 each.
- Original bytes hash matched the installed-flow evidence above.
- Initial scope: selected IDs/counts/pointers/states/profile fingerprint and original bytes, without restored HTTP probes. A subsequent [full restore exercise](issue17/restore-final-summary.md) compared all 74 tables / 578 fields / 81 rows before writes, then checked original users' login/read/download/citation/history HTTP behavior and post-delete denial/history replacement. Its five-row document-dependency fixture was added only to the restore database and is explicitly labelled. The temporary restore database was removed and the source remained unchanged. Physical erasure and model credential decryption were not claimed; see [operations](../../operations.md#7-已执行恢复演练及限制).

## Resource incident and test boundary

At 2026-11-15 12:43 Asia/Shanghai, Docker Desktop's engine API returned HTTP 500 and logged `no route to host` to its internal engine. The Docker WSL VM reported approximately 7.75 GiB total memory, 84 MiB available, 2 GiB swap fully used, and load average above 160. PostgreSQL connection attempts and the BGE health request timed out. Unrelated services and volumes were left untouched. After memory pressure subsided, the existing project-owned PostgreSQL and BGE containers were started and readiness succeeded. The final integrated suite passed 128 tests in 448.67 seconds and the [business/browser run](issue17/business-summary.md) passed. Earlier setup failures remain infrastructure failures, not business assertion passes.
