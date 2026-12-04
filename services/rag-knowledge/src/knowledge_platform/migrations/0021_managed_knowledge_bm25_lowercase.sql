-- Rebuild managed_knowledge_bm25_idx with lowercase=true so mixed-case SQL/ETL terms
-- (e.g. mysql/MySQL, doris/Doris, bigint/BIGINT) recall consistently in ParadeDB pg_search.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_search') THEN
        IF EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = current_schema()
              AND tablename = 'managed_knowledge_chunks'
              AND indexname = 'managed_knowledge_bm25_idx'
        ) THEN
            EXECUTE 'DROP INDEX IF EXISTS managed_knowledge_bm25_idx';
        END IF;
        BEGIN
            EXECUTE $sql$
                CREATE INDEX managed_knowledge_bm25_idx
                ON managed_knowledge_chunks
                USING bm25 (
                    id,
                    (title::pdb.jieba('search_mode=true', 'trim=true', 'lowercase=true', 'k1=1.2', 'b=0.75')),
                    (content::pdb.jieba('search_mode=true', 'trim=true', 'lowercase=true', 'k1=1.2', 'b=0.75')),
                    (ref_id::pdb.regex_pattern('[A-Za-z0-9]+([._:#+-][A-Za-z0-9]+)*', 'lowercase=true', 'k1=1.2', 'b=0.75')),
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
END
$$;
