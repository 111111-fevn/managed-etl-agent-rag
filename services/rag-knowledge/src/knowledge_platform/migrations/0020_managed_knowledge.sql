-- Managed ETL-Agent multi-tenant knowledge chunks with hard scope isolation
-- and idempotent upsert by (scope, tenant_id, project_id, ref_id).

CREATE TABLE IF NOT EXISTS managed_knowledge_chunks (
    id text PRIMARY KEY,
    scope text NOT NULL CHECK (scope IN ('project_scoped', 'global_readonly')),
    tenant_id text NOT NULL DEFAULT '',
    project_id text NOT NULL DEFAULT '',
    source_kind text NOT NULL CHECK (
        source_kind IN (
            'glossary',
            'metadata_summary',
            'engine_rule',
            'frozen_version_example',
            'error_playbook'
        )
    ),
    ref_id text NOT NULL,
    parent_ref_id text,
    title text NOT NULL,
    content text NOT NULL,
    content_sha256 text NOT NULL,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    embedding_json jsonb,
    embedding_model text,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT managed_knowledge_scope_contract CHECK (
        (
            scope = 'global_readonly'
            AND tenant_id = ''
            AND project_id = ''
            AND source_kind IN ('glossary', 'engine_rule', 'error_playbook')
        )
        OR (
            scope = 'project_scoped'
            AND tenant_id <> ''
            AND project_id <> ''
        )
    ),
    CONSTRAINT managed_knowledge_unique_ref UNIQUE (scope, tenant_id, project_id, ref_id)
);

CREATE INDEX IF NOT EXISTS managed_knowledge_scope_idx
    ON managed_knowledge_chunks (scope, tenant_id, project_id, source_kind);

CREATE INDEX IF NOT EXISTS managed_knowledge_parent_idx
    ON managed_knowledge_chunks (scope, tenant_id, project_id, parent_ref_id);

-- Optionally add native pgvector column & pg_search BM25 index when extensions are installed.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'managed_knowledge_chunks'
              AND column_name = 'embedding'
        ) THEN
            EXECUTE 'ALTER TABLE managed_knowledge_chunks ADD COLUMN embedding vector';
        END IF;
    END IF;
END
$$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_search') THEN
        IF NOT EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = current_schema()
              AND tablename = 'managed_knowledge_chunks'
              AND indexname = 'managed_knowledge_bm25_idx'
        ) THEN
            BEGIN
                EXECUTE $sql$
                    CREATE INDEX managed_knowledge_bm25_idx
                    ON managed_knowledge_chunks
                    USING bm25 (
                        id,
                        (title::pdb.jieba('search_mode=true', 'trim=true', 'lowercase=false', 'k1=1.2', 'b=0.75')),
                        (content::pdb.jieba('search_mode=true', 'trim=true', 'lowercase=false', 'k1=1.2', 'b=0.75')),
                        (ref_id::pdb.regex_pattern('[A-Za-z0-9]+([._:#+-][A-Za-z0-9]+)*', 'lowercase=false', 'k1=1.2', 'b=0.75')),
                        source_kind, scope, tenant_id, project_id
                    )
                    WITH (key_field = 'id')
                $sql$;
            EXCEPTION WHEN OTHERS THEN
                EXECUTE $sql$
                    CREATE INDEX managed_knowledge_bm25_idx
                    ON managed_knowledge_chunks
                    USING bm25 (id, title, content, ref_id, source_kind, scope, tenant_id, project_id)
                    WITH (key_field = 'id')
                $sql$;
            END;
        END IF;
    END IF;
END
$$;
