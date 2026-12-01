insert into storage.buckets (id, name, public, file_size_limit)
values ('zhixu-files', 'zhixu-files', false, 20971520)
on conflict (id) do update
set public = excluded.public, file_size_limit = excluded.file_size_limit;

create policy "Zhixu invited users own their files"
on storage.objects for all to authenticated
using (
    bucket_id = 'zhixu-files'
    and (storage.foldername(name))[1] = (select auth.uid())::text
    and (select auth.jwt()->'app_metadata'->'zhixu_invited') = 'true'::jsonb
)
with check (
    bucket_id = 'zhixu-files'
    and (storage.foldername(name))[1] = (select auth.uid())::text
    and (select auth.jwt()->'app_metadata'->'zhixu_invited') = 'true'::jsonb
);

-- Prevent any broader policy on storage.objects from opening this bucket.
create policy "Zhixu files require invitation and path ownership"
on storage.objects as restrictive for all to public
using (
    bucket_id <> 'zhixu-files'
    or (
        (storage.foldername(name))[1] = (select auth.uid())::text
        and (select auth.jwt()->'app_metadata'->'zhixu_invited') = 'true'::jsonb
    )
)
with check (
    bucket_id <> 'zhixu-files'
    or (
        (storage.foldername(name))[1] = (select auth.uid())::text
        and (select auth.jwt()->'app_metadata'->'zhixu_invited') = 'true'::jsonb
    )
);
