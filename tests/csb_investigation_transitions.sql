-- Run against a disposable test schema AFTER applying the migration. Rolled back.
begin;
do $$
declare
    snapshot jsonb := '{"status":"current","title":"Transition fixture","source_url":"https://www.csb.gov/test-case/","listing_signature":"v1","incident_date":"1800-01-01","location":"Test, TX","description":"OLD DETAIL","reports":[{"title":"OLD REPORT"}],"release_date":null}';
    final_snapshot jsonb;
    tid bigint := 88888800001;
    first_seen timestamptz := '2024-01-01';
    case_id uuid;
    doc uuid;
    result text;
begin
    result := public.sync_csb_investigation(tid, snapshot, first_seen);
    if result <> 'inserted' then raise exception 'Expected insert, got %', result; end if;
    select id, document_id into strict case_id, doc from public.incidents where csb_investigation_id = tid;
    if public.sync_csb_investigation(tid, snapshot, first_seen) <> 'unchanged' then raise exception 'Duplicate'; end if;
    final_snapshot := snapshot || '{"status":"completed","title":"Closed fixture","source_url":"https://www.csb.gov/new-slug/","location":null,"status_text":null,"description":"FINAL DETAIL","reports":[],"release_date":"1801-01-01"}';
    -- A completed observation still wins if two runs arrive out of chronological order.
    if public.sync_csb_investigation(tid, final_snapshot, first_seen - interval '1 day') <> 'promoted'
        then raise exception 'Completion did not win'; end if;
    if public.sync_csb_investigation(tid, snapshot, first_seen + interval '1 year') <> 'stale'
        then raise exception 'Reverted to current'; end if;
    if public.sync_csb_investigation(tid, final_snapshot || '{"title":"Stale"}', first_seen - interval '2 days') <> 'stale'
        then raise exception 'Older completed snapshot was accepted'; end if;
    if not exists (select from public.incidents where id = case_id and csb_investigation = final_snapshot
                   and location is null and document_id = doc) then raise exception 'Partial replacement'; end if;
    if not exists (select from public.document_pages where document_id = doc and text like '%FINAL DETAIL%'
                   and text not like '%OLD%') then raise exception 'Stale searchable fields'; end if;
    if not exists (select from public.documents where id = doc and metadata->>'source_url' = final_snapshot->>'source_url')
        then raise exception 'Web source link not updated'; end if;
end $$;
rollback;
