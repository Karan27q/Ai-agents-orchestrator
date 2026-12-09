-- Supabase Security Advisor fixes for AI Workflow Automation Platform
-- Run once in Supabase SQL Editor. Safe and idempotent.
--
-- 1. Move `vector` extension out of `public` into `extensions` schema
--    (fixes "Extension in Public" warning; backend sets search_path to public, extensions).
CREATE SCHEMA IF NOT EXISTS extensions;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_extension e
        JOIN pg_namespace n ON n.oid = e.extnamespace
        WHERE e.extname = 'vector' AND n.nspname = 'public'
    ) THEN
        ALTER EXTENSION vector SET SCHEMA extensions;
    ELSIF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions;
    END IF;
END $$;

-- 2. Enable Row Level Security (RLS) on all tables in `public` and revoke
--    PostgREST `anon` / `authenticated` access.
--    Because FastAPI connects as the `postgres` owner role via DATABASE_URL,
--    backend queries bypass RLS and continue working normally while public
--    PostgREST API access is locked down (fixes all "RLS Disabled in Public" errors).
DO $$
DECLARE
    tbl RECORD;
BEGIN
    FOR tbl IN
        SELECT tablename
        FROM pg_tables
        WHERE schemaname = 'public'
    LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', tbl.tablename);
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM anon, authenticated', tbl.tablename);
    END LOOP;
END $$;
