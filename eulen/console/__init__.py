"""The staff console: the service behind the staff dashboard at `admin.eulen.ai`.

A separate service from the Eulen API (founder, 2026-12-28), run from this repository as the
`console` process (`Procfile`). The dashboard is a browser application served at the same
origin; it calls the console at `/api/...`, and the console does three things:

1. **Signs staff in with Google** (`google.py`) and keeps the session in a signed cookie
   (`session.py`). Staff are not Eulen users: nothing here touches a user account or the
   users' identity service.
2. **Authorizes every request against the staff allowlist**, `CONSOLE_STAFF_EMAILS`
   (`config/console.py`). One role: an address on the list may do everything below.
3. **Forwards a fixed table of operations** to the API's signed operator surface,
   `/internal/v1/admin/...` (`forwarding.py`), signing each with `ADMIN_API_SECRET` and
   naming the signed-in address as its `operator`.

It holds no database, storage, payment or mail credential, and has no public domain: the
dashboard's server passes `/api/*` to it over the private network.

## The contract

Everything below is what the dashboard is built against. Every response carries
`Cache-Control: no-store`, the repository's security headers and `X-Correlation-ID`. There
is no CORS: only the dashboard's own origin can read an answer.

### Routes

| Route | Answer |
|---|---|
| `GET /health` | `200 {"status": "alive"}`. No session needed. |
| `GET /api/auth/login` | `303` to Google. Sets the sign-in cookie. |
| `GET /api/auth/callback` | `303` to `<public url>/`, or to `<public url>/?sign_in=<code>`. |
| `GET /api/session` | `200 {"email", "csrf_token", "expires_at"}`, or `401`. |
| `POST /api/auth/logout` | `204`, and the session cookie cleared. A changing request. |
| `forwarding.OPERATIONS`, under `/api` | The API's own status and JSON body, unchanged. |

The callback opens the session or does not, and clears the sign-in cookie either way.
`sign_in` is `not_allowed` when Google verified the account and it is not on the allowlist,
and `failed` for everything else: a cancelled or expired sign-in, a state that does not
match, a token that does not verify. `expires_at` is an ISO 8601 instant in UTC, twelve
hours after sign-in; a session is never extended.

### Cookies

| Cookie | Holds | Lifetime |
|---|---|---|
| `__Host-eulen_console_session` | The session: address, expiry, CSRF token | 12 hours |
| `__Host-eulen_console_sign_in` | A sign-in in progress: state, nonce, PKCE verifier | 10 minutes |

Both are `HttpOnly; Secure; SameSite=Lax; Path=/` with no `Domain`. Where
`CONSOLE_PUBLIC_URL` is plain `http`, which the settings allow only for `localhost` and
`127.0.0.1`, the same cookies are set without the `__Host-` prefix and without `Secure`,
because a browser stores neither over `http`.

### Changing requests

`POST`, `PUT`, `PATCH` and `DELETE` must carry both:

- `X-CSRF-Token`: the `csrf_token` from `GET /api/session`;
- `Origin`: exactly `CONSOLE_PUBLIC_URL`, which a browser sends by itself.

An operation's body is `Content-Type: application/json`, a JSON object of at most 256 KiB.
Its `operator` is set by the console, whatever the body says. A read takes only the query
parameters its row lists, each at most once; any other is refused, not dropped.

### Errors

The console's own refusals have one shape, checked in this order:

    {"console_error": {"code": "<stable_snake_case>", "message": "<plain English>"}}

| Code | Status | When |
|---|---|---|
| `not_signed_in` | 401 | No session, or one that has ended or does not verify |
| `not_allowed` | 403 | The session's address is no longer on the allowlist |
| `csrf_failed` | 403 | A changing request without the token, or from another origin |
| `unknown_operation` | 404 | A path, method or query parameter not in the table, or a bad id |
| `invalid_request` | 400, 413, 415 | A body that is not a JSON object, too large, or not JSON |
| `api_unreachable` | 502 | The API did not answer. A change may or may not have been made |
| `api_refused` | 502 | The API refused the console's signature. Nothing was changed |

Anything else is the API's own answer to the operation, passed through with its status: its
validation errors and refusals have the shapes the API gives them, and none has a
`console_error` key. A failure nothing handled is a bare `500`.
"""
