"""The DDL this deployment applies (`vendors/supabase_auth/sql/`, §5.2, §6.2).

The 25-gate run passed with exactly this SQL, and two of those gates depend on it directly: the
`email_verified` claim `email_confirmed_at` produces, and the refusal of an unverified Microsoft
address. So the hook's text is compared to the harness's, normalised, and a difference fails here
rather than in production — where the failure would be a student who cannot spend a credit, or one
who can.

The role bootstrap cannot be compared textually, because it takes the service role's password from a
setting rather than a literal. What is checked instead is the shape: the role the service connects
as is created, the claim roles its tokens name are created, no role the proven configuration did not
have is invented, and the privileges the proven configuration did not need are not granted.
"""

from __future__ import annotations

import re
from pathlib import Path

from tools.identity_bakeoff.candidates.supabase import _HOOK_SQL, _ROLES_SQL

ROOT = Path(__file__).resolve().parents[3]
SQL = ROOT / "vendors" / "supabase_auth" / "sql"
HOOK = (SQL / "0002_email_verified_hook.sql").read_text(encoding="utf-8")
ROLES = (SQL / "0001_auth_roles.sql").read_text(encoding="utf-8")

COMMENT = re.compile(r"^\s*--.*$", re.M)
WHITESPACE = re.compile(r"\s+")


def normalise(statements: str) -> str:
    """The statements alone: comments removed, whitespace collapsed, case preserved."""
    return WHITESPACE.sub(" ", COMMENT.sub("", statements)).strip()


def test_the_hook_is_the_sql_the_gates_were_proven_against() -> None:
    assert normalise(HOOK) == normalise(_HOOK_SQL)


def test_the_service_role_is_the_one_gotrue_connects_as() -> None:
    assert "supabase_auth_admin" in ROLES
    assert "login" in ROLES
    assert "current_setting('eulen.auth_admin_password'" in ROLES, (
        "the password arrives as a session setting, so it never reaches an argument list"
    )


OWNER_ROLE = "postgres"
"""The role the official Postgres image creates as the database's owner, which the bake-off's
server therefore had without its bootstrap creating it. GoTrue's migration
`20240612123726_enable_rls_update_grants` grants to it by name, so the bootstrap creates it where a
server's owner has another name (CI's account-email run found that boot failing)."""


def test_no_role_is_invented_that_the_proven_configuration_did_not_have() -> None:
    """Every role created here is one the bake-off's server had: created by its bootstrap, or its
    owner."""
    created = set(re.findall(r"create role ([a-z_]+)", ROLES))
    proven = set(re.findall(r"create role ([a-z_]+)", _ROLES_SQL)) | set(
        re.findall(r"create role ([a-z_]+)", HOOK)
    )

    assert created <= proven | {OWNER_ROLE}
    assert {"supabase_auth_admin", "authenticated", "anon", "service_role", OWNER_ROLE} == created


def test_the_owner_role_is_created_only_where_it_is_missing_and_never_as_a_login() -> None:
    """On a server whose owner is `postgres` the statement must change nothing: creating it there
    would fail, and altering it would touch the owner."""
    assert (
        "if not exists (select 1 from pg_roles where rolname = 'postgres') then "
        "create role postgres nologin noinherit; end if;"
    ) in normalise(ROLES)
    assert "alter role postgres" not in normalise(ROLES)


def test_the_claim_roles_cannot_be_used_as_credentials() -> None:
    """They are values a token names, not logins: nothing in Eulen connects as them."""
    for role in ("authenticated", "anon", "service_role"):
        assert re.search(rf"create role {role} nologin", ROLES), f"{role} must be nologin"


def test_the_service_role_is_not_a_role_creator() -> None:
    """`createrole` was in the bake-off's bootstrap because it came from Supabase's stock role set.

    Nothing in GoTrue's migrations creates a role, so carrying it here would let the identity
    service mint roles for no return. The image's own boot is what proves the omission harmless: a
    migration that needed it would fail to start, and `identity-bakeoff.yml` runs the deployed
    candidate through the full battery.
    """
    assert "createrole" not in normalise(ROLES)


def test_the_hook_is_executable_only_by_the_service() -> None:
    assert (
        "grant execute on function public.custom_access_token_hook to supabase_auth_admin" in HOOK
    )
    assert "revoke execute on function public.custom_access_token_hook" in HOOK
    assert "public" in HOOK.split("revoke")[1], "the blanket grant a new function gets is revoked"
