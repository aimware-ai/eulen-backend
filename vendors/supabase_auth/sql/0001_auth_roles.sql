-- The role the identity service connects as, and the roles its tokens name.
--
-- Applied idempotently by `image/entrypoint.sh` **before** GoTrue starts, because GoTrue's own
-- migrations need the schema and the role they run as to exist. Running it on every boot rather
-- than once at provisioning is deliberate, and it is the same reasoning the backend's scheduler
-- uses for its recurring rows (`eulen/scheduler.py`): a bootstrap that only ever ran once is one
-- that cannot heal itself.
--
-- **Why a role of its own rather than the database's superuser.** GoTrue connects with the
-- credentials in `DATABASE_URL`, and this file creates the one it should be given. Handing it a
-- superuser would make every future upstream release's SQL a superuser's SQL, and the whole
-- contents of the `auth` schema — password hashes, confirmation tokens, refresh tokens — the
-- property of a service the product never inspects.
--
-- **Why not `createrole`.** The bake-off's configuration carried it, because it came from
-- Supabase's stock role set rather than from anything GoTrue asks for: nothing in GoTrue's
-- migrations creates a role. Carrying it here would let the identity service mint new roles in
-- the cluster for no return, so it is omitted and
-- `tools/identity_bakeoff/candidates/supabase_deployed.py` is what proves the omission harmless —
-- a migration that needed it would fail the image's boot and fail that candidate.
--
-- **The password arrives as a session setting, not as an argument.** `psql -v name=value` would put
-- the value in this process's argument list, which every other process in this container can read
-- out of `/proc`; a temporary file would leave it on disk for the length of the transaction. The
-- entrypoint instead exports `PGOPTIONS` carrying `eulen.auth_admin_password`, this file reads it
-- with `current_setting`, and the value never appears in an argument list or a file. It must equal
-- the password inside `DATABASE_URL`, because the service connects with that URL and this file only
-- sets the role's password.
--
-- The three claim roles are created because GoTrue's tokens *name* them (`role: authenticated`, and
-- `service_role` for admin-API tokens). Nothing in Eulen connects as them — there is no PostgREST
-- and no Postgres-side authorization anywhere in this design (§32.3) — but a token whose role name
-- does not exist is a token some future tool will refuse to trust, and three `nologin` rows cost
-- nothing. `nologin` on all three: they are claim values that must not be usable as credentials.

do $roles$
declare
  admin_password text := coalesce(current_setting('eulen.auth_admin_password', true), '');
begin
  if admin_password = '' then
    raise exception
      'eulen.auth_admin_password is not set: the entrypoint must export it in PGOPTIONS'
      using errcode = 'invalid_parameter_value';
  end if;

  if not exists (select 1 from pg_roles where rolname = 'supabase_auth_admin') then
    create role supabase_auth_admin noinherit login noreplication;
  end if;
  -- Reset on every boot rather than only on creation, so rotating the password is a restart.
  execute format('alter role supabase_auth_admin password %L', admin_password);

  if not exists (select 1 from pg_roles where rolname = 'authenticated') then
    create role authenticated nologin noinherit;
  end if;
  if not exists (select 1 from pg_roles where rolname = 'anon') then
    create role anon nologin noinherit;
  end if;
  if not exists (select 1 from pg_roles where rolname = 'service_role') then
    create role service_role nologin noinherit bypassrls;
  end if;

  -- GoTrue's own migration `20240612123726_enable_rls_update_grants` grants select on every `auth`
  -- table `to postgres with grant option`, so a role of that name must exist before the service's
  -- first boot or the migration, and with it the boot, fails with `role "postgres" does not exist`.
  -- A server whose owner is called `postgres` — the official image's default, and what the bake-off
  -- ran on — already has it, and this is a no-op; CI's account-email run, on a server whose owner
  -- is `eulen`, is where its absence was found. `nologin`: here it only receives those grants, and
  -- it must not become a way in.
  if not exists (select 1 from pg_roles where rolname = 'postgres') then
    create role postgres nologin noinherit;
  end if;

  -- Creating the schema is otherwise a superuser's job, and GoTrue's migrations expect to own
  -- theirs. The database name is read rather than written down because the service is configured
  -- with a connection string and never told which database it lands in.
  execute format('grant create on database %I to supabase_auth_admin', current_database());
end
$roles$;

create schema if not exists auth authorization supabase_auth_admin;

-- Every connection GoTrue opens then already looks at `auth`, which is what its own DDL and
-- queries assume.
alter role supabase_auth_admin set search_path = 'auth';

-- The hook function lives in `public` and reads `auth.users`; this is the grant that lets the role
-- executing it reach both. `public` already grants usage to everyone; the function's own grants are
-- in `0002_email_verified_hook.sql`.
grant usage on schema public to supabase_auth_admin;
