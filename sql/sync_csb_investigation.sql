-- Apply once in the same Supabase project as the existing PDF importer.
begin;

alter table public.incidents
    add column if not exists csb_investigation_id bigint,
    add column if not exists csb_investigation jsonb,
    add column if not exists csb_seen_at timestamptz;

create unique index if not exists incidents_csb_investigation_id_key
    on public.incidents (csb_investigation_id) where csb_investigation_id is not null;

create or replace function public.sync_csb_investigation(
    p_tid bigint, p_snapshot jsonb, p_seen_at timestamptz,
    p_link uuid default null, p_allow_new boolean default false
) returns text
language plpgsql security invoker set search_path = ''
as $$
declare
    prior public.incidents%rowtype;
    doc_id uuid;
    web_owned boolean;
    candidates uuid[];
    exact_matches uuid[];
    status text := p_snapshot->>'status';
    title_text text := p_snapshot->>'title';
    origin text := p_snapshot->>'source_url';
    occurred date := (p_snapshot->>'incident_date')::date;
    place text := p_snapshot->>'location';
    doc_meta jsonb := jsonb_build_object('kind', 'csb_investigation_web', 'source_url', origin);
    page_text text;
    outcome text;
begin
    if p_tid is null or p_tid < 1 or p_seen_at is null
       or status is null or status not in ('current','completed')
       or nullif(trim(title_text),'') is null or origin is null
       or origin !~ '^https://www[.]csb[.]gov/[^/]'
       or not (p_snapshot ?& array['incident_date','location','description','release_date','reports','listing_signature'])
       or jsonb_typeof(p_snapshot->'reports') <> 'array' then
        raise exception 'Invalid investigation snapshot for %', p_tid;
    end if;
    -- Concurrent or retried initial imports must agree before creating documents.
    perform pg_advisory_xact_lock(p_tid);
    select * into prior from public.incidents where csb_investigation_id = p_tid for update;
    if found then
        if p_link is not null and p_link <> prior.id then
            raise exception 'Investigation % is already attached to %', p_tid, prior.id;
        end if;
        if (prior.csb_investigation->>'status' = 'completed' and status = 'current')
           or (prior.csb_investigation->>'status' = status and prior.csb_seen_at > p_seen_at) then
            return 'stale';
        end if;
        if prior.csb_investigation = p_snapshot then
            update public.incidents set csb_seen_at = greatest(csb_seen_at, p_seen_at) where id = prior.id;
            return 'unchanged';
        end if;
    elsif p_link is not null then
        select * into strict prior from public.incidents where id = p_link for update;
        if prior.csb_investigation_id is not null then
            raise exception 'Incident % is already attached to CSB %', p_link, prior.csb_investigation_id;
        end if;
    elsif not p_allow_new then
        -- Dates/cities alone are insufficient identity. An uncertain match is reported
        -- for review rather than creating a duplicate or merging two different accidents.
        with legacy as (
            select i.id,
                lower(trim(i.title)) as name,
                lower(nullif(trim(i.metadata#>>'{accidental_release_event,company}'),'')) as company,
                lower(trim(split_part(coalesce(i.location, i.metadata#>>'{accidental_release_event,city}'), ',', 1))) as city,
                coalesce(i.incident_date, (i.metadata#>>'{accidental_release_event,incident_date}')::date) as event_date,
                coalesce(i.metadata->>'source_url', d.metadata->>'source_url') as original_url
            from public.incidents i join public.documents d on d.id = i.document_id
            where i.csb_investigation_id is null
        ), possible as (
            select *, (original_url = origin or (event_date = occurred and
                (name = lower(title_text) or
                 (city = lower(trim(split_part(place, ',', 1))) and length(company) >= 3
                  and left(lower(title_text),length(company)) = company
                  and substr(lower(title_text),length(company)+1,1) !~ '[a-z0-9]')))) as exact_match
            from legacy
            where original_url = origin or event_date = occurred
               or (name = lower(title_text) and (event_date is null or occurred is null))
        )
        select array_agg(id), array_agg(id) filter (where exact_match)
        into candidates, exact_matches from possible;
        if cardinality(exact_matches) = 1 then
            select * into strict prior from public.incidents where id = exact_matches[1] for update;
            if prior.csb_investigation_id is not null then
                raise exception 'Candidate % was concurrently linked; rerun the sync', prior.id;
            end if;
        elsif cardinality(candidates) > 0 then
            raise exception 'Review CSB % vs incident(s) %. Use --resolve %=UUID or --resolve %=new.',
                p_tid, candidates, p_tid, p_tid;
        end if;
    end if;

    if prior.id is null then
        doc_id := gen_random_uuid();
        insert into public.documents(id,source_type,external_id,title,filename,storage_path,page_count,year,metadata)
        values (doc_id,'csb',doc_id::text,title_text,'csb-investigation-' || p_tid || '.html',
                origin,1,extract(year from occurred),doc_meta);
        insert into public.incidents(id,document_id,title,start_page,end_page,incident_date,location,metadata,
                                     csb_investigation_id,csb_investigation,csb_seen_at)
        values (gen_random_uuid(),doc_id,title_text,1,1,occurred,place,'{"source":"csb_investigation_web"}',
                p_tid,p_snapshot,p_seen_at);
        web_owned := true;
        outcome := 'inserted';
    else
        doc_id := prior.document_id;
        select metadata->>'kind' = 'csb_investigation_web' into web_owned from public.documents where id = doc_id;
        outcome := case when prior.csb_investigation_id is null then 'linked'
                        when prior.csb_investigation->>'status' = 'current' and status = 'completed' then 'promoted'
                        else 'updated' end;
        -- Replace the entire source snapshot, including values and links removed by CSB.
        -- The fields transcribed from an independent PDF remain owned by that importer.
        update public.incidents set csb_investigation_id = p_tid, csb_investigation = p_snapshot,
            csb_seen_at = p_seen_at, title = case when web_owned then title_text else title end,
            incident_date = case when web_owned then occurred else incident_date end,
            location = case when web_owned then place else location end
        where id = prior.id;
        if web_owned then
            update public.documents set title = title_text, year = extract(year from occurred),
                storage_path = origin, metadata = doc_meta where id = doc_id;
        end if;
    end if;

    if web_owned then
        page_text := concat_ws(E'\n', title_text, status, occurred, place, p_snapshot->>'accident_type',
            p_snapshot->>'status_text', p_snapshot->>'description', p_snapshot->>'listing_excerpt', p_snapshot->>'release_date',
            (select string_agg(r->>'title', E'\n') from jsonb_array_elements(p_snapshot->'reports') r));
        insert into public.document_pages(document_id,page_number,text,metadata)
        values (doc_id,1,page_text,doc_meta)
        on conflict (document_id,page_number) do update set text = excluded.text, metadata = excluded.metadata;
    end if;
    return outcome;
end;
$$;

revoke all on function public.sync_csb_investigation(bigint,jsonb,timestamptz,uuid,boolean)
    from public, anon, authenticated;
grant execute on function public.sync_csb_investigation(bigint,jsonb,timestamptz,uuid,boolean) to service_role;
notify pgrst, 'reload schema';
commit;
