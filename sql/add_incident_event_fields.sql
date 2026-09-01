-- Structured values transcribed from the CSB Accidental Release Events tables.
alter table public.incidents
  add column if not exists fatality_count integer,
  add column if not exists serious_injury_count integer,
  add column if not exists property_damage_musd numeric,
  add column if not exists source_table_number integer,
  add column if not exists source_table_page integer;

do $$ begin
  if not exists (select 1 from pg_constraint where conname = 'incidents_fatality_count_nonnegative') then
    alter table public.incidents add constraint incidents_fatality_count_nonnegative check (fatality_count is null or fatality_count >= 0);
  end if;
  if not exists (select 1 from pg_constraint where conname = 'incidents_serious_injury_count_nonnegative') then
    alter table public.incidents add constraint incidents_serious_injury_count_nonnegative check (serious_injury_count is null or serious_injury_count >= 0);
  end if;
  if not exists (select 1 from pg_constraint where conname = 'incidents_property_damage_musd_nonnegative') then
    alter table public.incidents add constraint incidents_property_damage_musd_nonnegative check (property_damage_musd is null or property_damage_musd >= 0);
  end if;
end $$;

update public.incidents
set fatality_count = nullif(metadata->'accidental_release_event'->>'fatality', '')::integer,
    serious_injury_count = nullif(metadata->'accidental_release_event'->>'serious_injury', '')::integer,
    property_damage_musd = nullif(metadata->'accidental_release_event'->>'substantial_property_damage_musd', '')::numeric,
    source_table_number = nullif(metadata->'accidental_release_event'->>'number', '')::integer,
    source_table_page = 4
where metadata->>'source' = 'csb_accidental_release_events'
  and metadata ? 'accidental_release_event';
