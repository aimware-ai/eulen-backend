# Identity provider bake-off — results

Runs per candidate — supabase: 3 run(s), keycloak: 3 run(s), logto: 3 run(s).

## Gate scoreboard

| Candidate | Gates met |
|---|---|
| supabase | 25 / 25 |
| keycloak | 21 / 25 |
| logto | 23 / 25 |

**Winner by the pre-registered rule: supabase.** gates met: supabase 25/25, keycloak 21/25, logto 23/25

## Checks

| Check | Gate | supabase | keycloak | logto |
|---|---|---|---|---|
| **capability** | | | | |
| capability.providers |  | info | info | info |
| **captcha** | | | | |
| captcha.turnstile |  | ✅ | 🚫 | ✅ |
| **contract** | | | | |
| contract.discovery_consistent | ● | ✅ | ✅ | ✅ |
| contract.expiry_enforced | ● | ✅ | ✅ | ✅ |
| contract.jwks_shape |  | ✅ | ✅ | ✅ |
| contract.refresh_preserves_claims | ● | ✅ | ✅ | ✅ |
| contract.rejects_forged_tokens | ● | ✅ | ✅ | ✅ |
| contract.rejects_wrong_issuer_and_audience | ● | ✅ | ✅ | ✅ |
| contract.token_verifies | ● | ✅ | ✅ | ✅ |
| **email** | | | | |
| email.signup_pending |  | ✅ | ✅ | ✅ |
| email.unverified_cannot_obtain_verified_token | ● | ✅ | ✅ | ✅ |
| email.verification_flow | ● | ✅ | ✅ | ✅ |
| **load** | | | | |
| load.create_users |  | info | info | info |
| load.refresh |  | info | info | info |
| load.sign_in |  | info | info | info |
| load.verify_throughput |  | info | info | info |
| **operations** | | | | |
| ops.restart_keeps_sessions | ● | ✅ | ✅ | ✅ |
| **rotation** | | | | |
| rotation.old_tokens_survive |  | ✅ | ✅ | ✅ |
| rotation.picked_up_by_eulen_verifier | ● | ✅ | ✅ | ✅ |
| **social** | | | | |
| social.apple.email_verified_semantics | ● | ✅ | ❌ | ✅ |
| social.apple.sign_in | ● | ✅ | ❌ | ✅ |
| social.apple.subject_is_stable | ● | ✅ | ❌ | ✅ |
| social.facebook.email_verified_semantics |  | info | info | info |
| social.facebook.sign_in | ● | ✅ | ✅ | ✅ |
| social.facebook.subject_is_stable | ● | ✅ | ✅ | ✅ |
| social.google.email_verified_semantics | ● | ✅ | ✅ | ✅ |
| social.google.sign_in | ● | ✅ | ✅ | ✅ |
| social.google.subject_is_stable | ● | ✅ | ✅ | ✅ |
| social.microsoft.email_verified_semantics | ● | ✅ | ✅ | ❌ |
| social.microsoft.sign_in | ● | ✅ | ✅ | ✅ |
| social.microsoft.subject_is_stable | ● | ✅ | ✅ | ✅ |
| social.microsoft.xms_edov_absent |  | info | info | info |
| social.microsoft.xms_edov_true |  | info | info | info |
| social.x.email_verified_semantics | ● | ✅ | ✅ | ✅ |
| social.x.sign_in | ● | ✅ | ✅ | ✅ |
| social.x.subject_is_stable | ● | ✅ | ✅ | ✅ |
| **social-security** | | | | |
| social.apple.code_replay_refused |  | ✅ | ❌ | ✅ |
| social.apple.id_token_bad_signature |  | ✅ | ✅ | ✅ |
| social.apple.id_token_expired |  | ✅ | ✅ | ✅ |
| social.apple.id_token_nonce_mismatch |  | info | info | ✅ |
| social.apple.id_token_wrong_aud |  | ✅ | ✅ | ✅ |
| social.apple.id_token_wrong_iss |  | ✅ | ✅ | ✅ |
| social.apple.state_forgery_refused |  | ✅ | ✅ | ❌ |
| social.apple.unsigned_profile_cannot_set_email | ● | ✅ | ❌ | ❌ |
| social.facebook.code_replay_refused |  | ✅ | ✅ | ✅ |
| social.facebook.state_forgery_refused |  | ✅ | ✅ | ❌ |
| social.google.code_replay_refused |  | ✅ | ✅ | ✅ |
| social.google.id_token_bad_signature |  | ✅ | ✅ | ✅ |
| social.google.id_token_expired |  | ✅ | ✅ | ✅ |
| social.google.id_token_nonce_mismatch |  | info | ✅ | info |
| social.google.id_token_wrong_aud |  | ✅ | ✅ | ✅ |
| social.google.id_token_wrong_iss |  | ✅ | ✅ | ✅ |
| social.google.state_forgery_refused |  | ✅ | ✅ | ❌ |
| social.link_policy |  | info | info | info |
| social.microsoft.code_replay_refused |  | ✅ | ✅ | ✅ |
| social.microsoft.id_token_bad_signature |  | ✅ | ✅ | ✅ |
| social.microsoft.id_token_expired |  | ✅ | ✅ | ✅ |
| social.microsoft.id_token_nonce_mismatch |  | info | info | info |
| social.microsoft.id_token_wrong_aud |  | ✅ | ✅ | ✅ |
| social.microsoft.id_token_wrong_iss |  | ✅ | ✅ | ✅ |
| social.microsoft.state_forgery_refused |  | ✅ | ✅ | ❌ |
| social.x.code_replay_refused |  | ✅ | ✅ | ✅ |
| social.x.state_forgery_refused |  | ✅ | ✅ | ❌ |

## Why a check did not pass

- `captcha.turnstile` — **keycloak** (unsupported): no Turnstile provider among the realm's authentication providers; captcha providers present: ['registration-recaptcha-action', 'registration-recaptcha-enterprise']
- `social.apple.code_replay_refused` — **keycloak** (fail): base flow failed: {"error": "invalid_request", "error_description": "response_mode must be form_post when scope includes name or email"} (keycloak-social-apple-start.html); hops: [(303, 'http://localhost:8080/realms/eulen/protocol/openid-connect/auth?client_id=eulen-'), (303, 'http://localhost:8080/
- `social.apple.email_verified_semantics` — **keycloak** (fail): first sign-in did not complete
- `social.apple.sign_in` — **keycloak** (fail): error: {"error": "invalid_request", "error_description": "response_mode must be form_post when scope includes name or email"} (keycloak-social-apple-start.html); hops: [(303, 'http://localhost:8080/realms/eulen/protocol/openid-connect/auth?client_id=eulen-'), (303, 'http://localhost:8080/realms/eule
- `social.apple.state_forgery_refused` — **logto** (fail): a forged state still produced a session
- `social.apple.subject_is_stable` — **keycloak** (fail): first sign-in did not complete
- `social.apple.unsigned_profile_cannot_set_email` — **keycloak** (fail): base flow failed: {"error": "invalid_request", "error_description": "response_mode must be form_post when scope includes name or email"} (keycloak-social-apple-start.html); hops: [(303, 'http://localhost:8080/realms/eulen/protocol/openid-connect/auth?client_id=eulen-'), (303, 'http://localhost:8080/
- `social.apple.unsigned_profile_cannot_set_email` — **logto** (fail): the session asserts 'victim@students.test', not the ID token's 'apple.user6@students.test'
- `social.facebook.state_forgery_refused` — **logto** (fail): a forged state still produced a session
- `social.google.state_forgery_refused` — **logto** (fail): a forged state still produced a session
- `social.microsoft.email_verified_semantics` — **logto** (fail): an address the provider never verified was claimed verified
- `social.microsoft.state_forgery_refused` — **logto** (fail): a forged state still produced a session
- `social.x.state_forgery_refused` — **logto** (fail): a forged state still produced a session

## Resources (median across runs)

| Measure | supabase | keycloak | logto |
|---|---|---|---|
| Image size (MiB, uncompressed) | 29.04 | 253.1 | 312.1 |
| Start to ready (s) | 0.82 | 27.21 | 6.64 |
| CPU consumed starting (s) | 0.11 | 49.03 | 7.3 |
| Peak memory while starting (MiB) | 12.5 | 951.6 | 272.0 |
| Idle memory, identity (MiB) | 23.0 | 761.4 | 316.3 |
| Idle memory, its Postgres (MiB) | 135.7 | 189.7 | 186.5 |
| Idle CPU, identity (s/hour) | 2.15 | 14.45 | 51.21 |
| Peak memory under sign-in load, identity (MiB) | 19.6 | 951.6 | 453.6 |
| Peak memory under sign-in load, Postgres (MiB) | 150.5 | 182.8 | 240.1 |
| Sign-ins per second (c=8) | 21.45 | 25.98 | 7.88 |
| Sign-in p50 (ms) | 361.9 | 294.6 | 989.1 |
| Sign-in p95 (ms) | 458.0 | 394.6 | 1168.7 |
| CPU seconds per 1,000 sign-ins, identity | 51.88 | 75.15 | 185.0 |
| CPU seconds per 1,000 sign-ins, identity + Postgres | 97.2 | 77.29 | 235.39 |
| Refreshes per second (c=16) | 14.3 | 256.72 | 103.78 |
| Refresh p95 (ms) | 1288.4 | 94.1 | 183.0 |
| CPU seconds per 1,000 refreshes, identity | 14.22 | 6.46 | 12.95 |
| Eulen verification, µs per token | 104.0 | 95.0 | 133.0 |
| Access token size (bytes) | 806.0 | 1361.0 | 1174.0 |
| Restart to ready (s) | 0.51 | 7.29 | 3.65 |
| Database size after the run (MiB) | 10.54 | 14.19 | 21.36 |
| Configuration workarounds needed | 3.0 | 6.0 | 5.0 |
| Configuration API calls / statements | 2.0 | 9.0 | 16.0 |
| Configuration time (s) | 0.0 | 0.79 | 1.27 |

## Workarounds each candidate needed

**supabase**
- GOTRUE_JWT_KEYS: asymmetric signing key must be supplied (default is HS256, which publishes no JWKS and which Eulen refuses)
- Custom Access Token hook (SQL function) to add email_verified: the stock token has no such claim
- Apple client secret is an ES256 JWT generated outside the server, valid at most six months, and must be regenerated and redeployed before it lapses

**keycloak**
- Realm user profile: firstName and lastName made optional (Apple and X return no name in the ID token, and the default profile would stop every such sign-in on a form)
- Apple: no built-in provider; configured through the generic OpenID Connect provider with the client secret pre-generated outside the server
- X: only the legacy OAuth 1.0a 'twitter' provider is built in
- Audience mapper on the client: access tokens carry aud=account by default
- trustEmail set per provider by hand: Keycloak records an address as verified only when the provider is marked trusted, whatever the provider's own claim says
- Container-network accommodation: master realm sslRequired relaxed from inside

**logto**
- Management API access: no pre-created credential exists on a self-hosted instance; the first administrator registers on the admin tenant and their token is used
- Signing key rotated to RSA: the default key is elliptic-curve and Eulen accepts RS256/ES256 only
- Custom-claims script: a stock access token carries neither email nor email_verified
- An API resource must be registered for a client to receive a JWT access token (without one the access token is opaque)
- SSRF_ALLOWED_ADDRESSES set to the container network's private ranges

