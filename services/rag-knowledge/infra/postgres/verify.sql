\set ON_ERROR_STOP on
\pset pager off
SELECT version();
SHOW server_version_num;
SHOW shared_preload_libraries;
SELECT extname, extversion FROM pg_extension
WHERE extname IN ('vector', 'pg_search') ORDER BY extname;
DO $versions$
BEGIN
    IF current_setting('server_version_num') <> '170011'
       OR (SELECT extversion FROM pg_extension WHERE extname = 'vector') IS DISTINCT FROM '0.8.6'
       OR (SELECT extversion FROM pg_extension WHERE extname = 'pg_search') IS DISTINCT FROM '0.26.4' THEN
        RAISE EXCEPTION 'Expected PostgreSQL 17.11, vector 0.8.6 and pg_search 0.26.4';
    END IF;
END
$versions$;

-- Isolated, transaction-scoped fixtures; no business schemas or records survive.
BEGIN;
CREATE SCHEMA infra_smoke;
CREATE TABLE infra_smoke.documents (
    id bigint PRIMARY KEY,
    body text NOT NULL,
    embedding vector(3) NOT NULL
);
INSERT INTO infra_smoke.documents VALUES
    (1, 'knowledge platform search', '[1,0,0]'),
    (2, 'knowledge database handbook', '[0.8,0.2,0]'),
    (3, 'unrelated cooking recipe', '[0,1,0]');
CREATE INDEX documents_vector ON infra_smoke.documents USING hnsw (embedding vector_l2_ops);
CREATE INDEX documents_bm25 ON infra_smoke.documents USING bm25 (id, body) WITH (key_field='id');

SELECT id, embedding <-> '[1,0,0]'::vector AS distance
FROM infra_smoke.documents ORDER BY embedding <-> '[1,0,0]'::vector, id LIMIT 2;
SELECT id, body, paradedb.score(id) AS score
FROM infra_smoke.documents WHERE body @@@ 'knowledge'
ORDER BY score DESC, id;
DO $queries$
DECLARE
    vector_ids bigint[];
    bm25_ids bigint[];
BEGIN
    SELECT array_agg(id ORDER BY distance, id) INTO vector_ids FROM (
        SELECT id, embedding <-> '[1,0,0]'::vector AS distance
        FROM infra_smoke.documents ORDER BY distance, id LIMIT 2
    ) nearest;
    IF vector_ids IS DISTINCT FROM ARRAY[1,2]::bigint[] THEN
        RAISE EXCEPTION 'Unexpected vector results: %', vector_ids;
    END IF;
    SELECT array_agg(id ORDER BY id) INTO bm25_ids
    FROM infra_smoke.documents WHERE body @@@ 'knowledge';
    IF bm25_ids IS DISTINCT FROM ARRAY[1,2]::bigint[] THEN
        RAISE EXCEPTION 'Unexpected BM25 results: %', bm25_ids;
    END IF;
END
$queries$;
ROLLBACK;
SELECT 'version/vector/BM25 assertions passed; smoke fixtures rolled back' AS result;
