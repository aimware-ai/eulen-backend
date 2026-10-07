"""Automatic rotation for the two credentials Eulen's identity provider cannot run without.

Both credentials are *derived*, which is what makes rotating them a computation rather than a trip
to a vendor's dashboard:

* **Apple's OAuth client secret** is not a stored string. It is an ES256 JWT minted from the team's
  Apple signing key, with `iss` = team id, `sub` = the Services ID, and `aud` =
  `https://appleid.apple.com`; a lifetime Apple caps at six months
  (`developer.apple.com/documentation/sign_in_with_apple/generate_and_validate_tokens`).
  A second JWT over the same claims and the same key is accepted alongside the first while both
  are unexpired, so the replacement has no window in which Apple refuses it.
* **Supabase Auth's JWT signing keys** are generated, not issued. GoTrue takes a *set* of JWKs in
  `GOTRUE_JWT_KEYS` (`internal/conf/jwk.go`), signs with the single key whose `key_ops` contains
  `sign`, refuses a set with two such keys (`JwtKeysDecoder.Validate`), and publishes the public
  half of *every* key in the set at `/.well-known/jwks.json`.

**How the new material reaches a running GoTrue: a watched configuration directory, not a restart.**
`auth --config-dir <dir>` starts GoTrue's reloader (`cmd/serve_cmd.go`), which watches that
directory and, on a change, builds a whole new `GlobalConfiguration` and swaps the HTTP handler for
it (`reloader.AtomicHandler`). In-flight requests finish on the handler they started with, so a
rotation is invisible to a student mid-request. Within that directory GoTrue reads `.env` and
`.json` files in sorted filename order and lets each one **override the process environment**
(`internal/conf/confload/loader.go`, `merge(..., true)`), which is what lets a file change a key
that was set in the container's environment at boot. Two consequences shape everything below:

* Only GoTrue configuration may live in that directory. A single JSON file holds the managed values.
* Every file in it must unmarshal into a flat `map[string]string`: a nested or non-string value
  makes the *reload itself* fail, so the tool's own state, audit trail and key material live
  beside the directory rather than in it.

**Layout**, rooted at a directory the deployment mounts into both the tool and GoTrue:

    <base>/config/50-managed.json   the watch directory; the only file GoTrue is told about
    <base>/state/rotation.json      the rotation state machine: keys, states and deadlines
    <base>/state/audit.jsonl        append-only record of every change and its outcome
    <base>/state/previous/          the last-good configuration, for rollback
    <base>/keys/                    private material this tool generated, mode 0600

**The key states**, because "published" and "signing" are not the same moment:

    pending   public half only: in the JWKS, not signing. Steady state for one propagation delay.
    active    the single signing key. Signs every new token.
    retiring  was active, public half only, still published so tokens already minted keep verifying.
    (dropped) removed once the longest-lived token it signed cannot still be in circulation.

Publishing before signing is what makes JWKS propagation safe for a client that caches the
document: by the time a token carries the new `kid`, that `kid` has been in the JWKS for at least a
propagation delay. Retiring after it stops signing is what makes the change invisible to tokens
already issued.
"""
