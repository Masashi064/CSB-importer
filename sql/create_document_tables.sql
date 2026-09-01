-- Run manually in Supabase. Additive only: creates a new table for structured, page-level
-- table extraction (Requirement: "Add structured table extraction to the CSB importer").
--
-- Design notes:
--   * References documents(id), not document_pages(id). document_pages rows do not have a
--     client-known id at insert time (it is server-generated), so this table follows the same
--     (document_id, page_number) convention already used by document_images rather than adding
--     a page_id lookup. Join to document_pages on (document_id, page_number) if needed.
--   * `rows`/`headers` hold the raw structural extraction (never overwritten). `parsed` holds
--     the CSB Accidental Release Events normalized result when table_type is
--     'accidental_release_events'; it is null for generic tables. Both are kept side by side
--     per "the normalized result should not replace the raw table extraction."
--   * No anon/authenticated SELECT policy is added here -- a frontend table UI is explicitly
--     out of scope for this change. The importer writes with the service-role key, which
--     bypasses RLS. Add a public read policy (mirroring sql/frontend_incident_taxonomy_select.sql
--     in incident-db) when that frontend work begins.

create table if not exists public.document_tables (
  id uuid primary key,
  document_id uuid not null references public.documents(id) on delete cascade,
  page_number integer not null,
  table_index integer not null,
  table_type text not null default 'generic',
  extraction_method text not null,
  title text,
  headers jsonb,
  rows jsonb not null,
  parsed jsonb,
  bbox jsonb,
  metadata jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now(),
  constraint document_tables_document_page_index_key unique (document_id, page_number, table_index),
  constraint document_tables_table_type_check check (table_type in ('generic', 'accidental_release_events'))
);

create index if not exists document_tables_document_id_idx on public.document_tables (document_id);
create index if not exists document_tables_document_page_idx on public.document_tables (document_id, page_number);
create index if not exists document_tables_table_type_idx on public.document_tables (table_type);

alter table public.document_tables enable row level security;
-- Intentionally no policies yet: only the service-role key (used by this importer) can read or
-- write until a public read policy is added alongside the future frontend table UI.
