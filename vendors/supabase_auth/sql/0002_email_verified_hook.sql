-- The claim Eulen's contract requires, and the reason this integration exists at all.
--
-- A stock GoTrue access token has no `email_verified`. `eulen/accounts/identity.py` reads the claim
-- at the top level of the token and treats its *absence* as unverified — deliberately, because §6.2's
-- gate is a hard entitlement block and a missing claim resolving to "verified" would open it for
-- every provider that publishes no such claim at all. Without this function every student created by
-- this service would be unable to spend a credit while appearing, to themselves, to be signed in.
--
-- **The hook is the mechanism, and it is the only one.** GoTrue runs a configured Custom Access Token
-- function over the claim set of every token it mints, and takes whatever it returns. It is
-- configured by `GOTRUE_HOOK_CUSTOM_ACCESS_TOKEN_*` in `config/auth.env.example`; this file is the
-- function those variables name.
--
-- **`email_confirmed_at` rather than the provider's own flag.** The hook derives the claim from
-- *this service's* record that the address was confirmed, not from whatever the identity provider
-- asserted. That distinction is the whole of why it is safe here: Facebook returns addresses it has
-- not verified, and Microsoft asserts `email_verified` from `xms_edov` which is absent often enough
-- to be untrustworthy. Deriving from the local record means a provider cannot open §6.2's gate by
-- claiming more than it knows, and it is what makes the bake-off's Microsoft and Apple cases behave.
--
-- **GoTrue refuses the output if its shape is wrong**, against a schema it validates every token
-- against, so a mistake here is a failed sign-in rather than an unverified session: the hook runs on
-- the sign-in path and a rejection is visible immediately. The function is `stable`, which is honest
-- about what it does — it reads a row and does not write — and `secdef` is deliberately *not* set:
-- it executes with the permissions of the role GoTrue calls it as, which owns the `auth` schema and
-- needs nothing more.
--
-- This text is the bake-off's, unchanged, and
-- `tests/vendors/supabase_auth/test_sql_parity.py` fails if it drifts from the SQL the 25-gate run
-- was proven against — because the gate that depends on it is the one that decides whether a student
-- can be charged.

create or replace function public.custom_access_token_hook(event jsonb)
returns jsonb language plpgsql stable as $$
declare
  claims jsonb;
  confirmed boolean;
begin
  select email_confirmed_at is not null into confirmed
    from auth.users where id = (event->>'user_id')::uuid;
  claims := event->'claims';
  claims := jsonb_set(claims, '{email_verified}', to_jsonb(coalesce(confirmed, false)));
  return jsonb_set(event, '{claims}', claims);
end;
$$;

-- Only the identity service may call it. `authenticated` and `anon` are the roles a *token* names,
-- and a student's own token must not be able to reach a function that reads `auth.users` — the
-- revoke is what closes that, and it is why the blanket grant to `public` that a new function gets
-- is not left in place.
grant execute on function public.custom_access_token_hook to supabase_auth_admin;
revoke execute on function public.custom_access_token_hook from authenticated, anon, public;
