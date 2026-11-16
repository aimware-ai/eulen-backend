# `docs/integration-eulen.md` — provenance

The file beside this one is the v1 Track A↔Eulen webhook contract as Track A last
published it in `aimware-ai/aimware-backend`, **verbatim but for one founder amendment**
(below). This repository cites it as the contract §23 implements against
(`EULEN_BACKEND_ARCHITECTURE.md` §23.2; the signature scheme in
`eulen/analytics/signing.py`), and — because Track A has since removed the file — this copy
is where that published text remains readable. Nothing in it is this repository's to edit
on its own initiative: the amendment was the founders' decision for both tracks.

| | |
|---|---|
| Source | `aimware-ai/aimware-backend` (private), `docs/integration-eulen.md` |
| Content revision | `83bd8258974c4738877d3fc087178ec8cde9e964` (2026-09-23; taken 2026-10-16) |
| Git blob SHA, as published | `8e5df1b7d69a1a2d1eb77b76470be0476578ceb6` |
| Content SHA-256, as published | `9aec17734dc4ed3702ddee93e1ce0abf2028a8499c5cd24ed358924969991e99` (LF) |
| Size, as published | 11,425 bytes |
| Git blob SHA, as amended | `60fb6ab7f712cfa6fa97458b62e4c265bedbc736` |
| Content SHA-256, as amended | `5c7da026b40f32c276a865a6ad8588e374f861ba1909f0ee172ca76c1dd0290b` (LF) |
| Size, as amended | 11,437 bytes |

**Amended 2026-11-12 (founder; `EULEN_BACKEND_ARCHITECTURE.md` §32.111).** §4's
`user.plan_changed` row names the plans Eulen actually has: `"idle" | "plus" | "pro" |
"max"` for both `previous_plan` and `new_plan`, in place of the published
`"idle" | "mach" | "escape"`. Eulen renamed its paid plans (§32.107) and added one
(§32.109), and sends the new names; the founders chose to standardise both tracks on them
directly, with no mapping of the old names, since neither environment is in production.
Track A's receiver and dashboard adopt the same vocabulary in the same change. No other
byte differs from the published revision. Upstream has no file to republish into, so this
amended copy is the contract of record for both tracks.

**Removed upstream.** `aimware-ai/aimware-backend` deleted the file at commit
`5d53a702dff3de4dd97a0ed65c321c19930c9e19` (2026-09-25, "docs: delete the eight obsolete
reference documents under docs/"), whose message states that nothing was "archived,
migrated, summarized, renamed, or recreated elsewhere". The revision above is therefore
the last published text of the contract, and this snapshot is its version of record in
Eulen's repository. Whether Track A intends the v1 integration to continue on this text,
or to supersede it, is Track A's and the founders' to state — nothing here changes §23's
decided direction, which is that Track A owns the contract and Eulen implements it as
published.

**Conformance status of Eulen's implementation** — checked by reading the code against
this revision on 2026-10-16, not assumed:

- **Conformant.** The envelope (`schema_version`, `event_id`, `event_type`, `occurred_at`,
  `data`), the signature scheme and its 300-second tolerance, `event_id` reuse on retry,
  the `200`/`400`/`429`/`503` response handling, and `occurred_at`-then-`event_id`
  ordering with `GET /internal/v1/events` returning the stored envelopes verbatim.
- **Corrected to the published shapes in the branch that added this record.**
  `user.registered` carries `role`, `university` and `major` (null at registration, where
  nothing is set yet); `user.plan_changed` carries `previous_plan`/`new_plan`;
  `institution.license_activated` carries `seats`; `abuse.flag_raised` carries `detail`.
- **Corrected to the published shapes on 2026-11-16** (founder decisions,
  `EULEN_BACKEND_ARCHITECTURE.md` §32.114), the three held here until then, after reading
  Track A's receiver (`aimware/reporting/eulen_aggregation.py` at `e8972b5`), which sums
  `credits_used` across every summary and keeps each component's latest status.
  `usage.window_summary` is one `{user_id, window, credits_used, credits_limit,
  overage_credits_used}` event per student and window for each settled period of that
  window's length in which the student was charged, so those sums are real totals — it was
  one batched `{window, accounts: [...]}` event an hour. `system.health_snapshot` is one
  `{component, status, detail}` event per component — the dependencies readiness probes and
  the four thresholded monitored signals — where it was §25.3's seven-metric snapshot. And a
  disposable-domain signup's `signal` is `email_verification_failed`, with
  `detail: "disposable_domain"`, where it was `disposable_email`, outside §4's four values.

**Verify the copy** — it must hash to the amended blob above:

```
git hash-object docs/integration-eulen.md   # 60fb6ab7f712cfa6fa97458b62e4c265bedbc736
```

`tests/eulen/accounts/test_subscriptions.py` also checks that the amended row lists exactly
the plans `Tier` can send.

**Check whether upstream has republished or moved the file** — its commit history is the
place a successor would appear:

```
gh api 'repos/aimware-ai/aimware-backend/commits?path=docs/integration-eulen.md' --jq '.[].sha'
```

**Refresh** — `ref=` pins the revision, so this reproduces exactly the copy *as published*,
which would undo the amendment: reapply it, and check the amended blob. A republished
successor replaces the SHA, the hashes and the citations in the same commit:

```
gh api -H 'Accept: application/vnd.github.raw' \
  'repos/aimware-ai/aimware-backend/contents/docs/integration-eulen.md?ref=83bd8258974c4738877d3fc087178ec8cde9e964' \
  > docs/integration-eulen.md
```
