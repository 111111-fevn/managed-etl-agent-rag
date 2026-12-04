\set ON_ERROR_STOP on
CREATE EXTENSION IF NOT EXISTS vector VERSION '0.8.6';
CREATE EXTENSION IF NOT EXISTS pg_search VERSION '0.26.4';
DO $versions$
BEGIN
    IF current_setting('server_version_num') <> '170011' THEN
        RAISE EXCEPTION 'Expected PostgreSQL 17.11, got %', version();
    END IF;
    IF (SELECT extversion FROM pg_extension WHERE extname = 'vector') <> '0.8.6'
       OR (SELECT extversion FROM pg_extension WHERE extname = 'pg_search') <> '0.26.4' THEN
        RAISE EXCEPTION 'Extension versions do not match the source module contract';
    END IF;
END
$versions$;
