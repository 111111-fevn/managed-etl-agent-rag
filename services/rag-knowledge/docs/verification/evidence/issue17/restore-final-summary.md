# Restore verification

The existing custom PostgreSQL dump was restored with `pg_restore --exit-on-error --no-owner --no-privileges` into a newly created, isolated database. The full sanitized HTTP trace and table-hash inventory are in [`restore-final.json`](restore-final.json).

Before any verification writes, the original and restored `public` plus `retrieval` schemas matched across 74 tables, 578 fields and 81 rows using field and relational row hashes. Two restored users logged in; original document, FAQ, chunks, download, citation and history routes returned 200. Downloaded bytes matched the recorded backup SHA-256 `1252837023b1c4753fa44de348d451fb628cbdd5a02e78b314339aee7d9790b6`.

The source backup did not contain a document-backed chat turn. To test deletion bypass behavior, verification added a clearly separate five-row SQL fixture only to the restored database after baseline comparison. Its citation was readable and history answer visible before deletion. After DELETE returned 200, document, download, chunks and old-snapshot document citation returned 404; history returned 200 with the prior answer replaced by “该回答所依据的资料已不可用”. A separate FAQ citation/history remained accessible, consistent with FAQ's independent authorization and source lifecycle. The restored database was dropped and independently confirmed absent; all 74 source tables retained their original hashes.

This verifies public API authorization after logical deletion, not physical erasure: storage accessed through a previously authorized internal pin can still read retained bytes. The document-backed deletion case is a supplemental SQL fixture, not data present in the backup, and the chat turn was not produced by a live model.
