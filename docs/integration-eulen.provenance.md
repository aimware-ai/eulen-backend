# `docs/integration-eulen.md` — provenance

The file beside this one is a **verbatim copy** of the v1 Track A↔Eulen webhook contract
as Track A last published it in `aimware-ai/aimware-backend`. This repository cites it as
the contract §23 implements against (`EULEN_BACKEND_ARCHITECTURE.md` §23.2; the signature
scheme in `eulen/analytics/signing.py`), and — because Track A has since removed the file
— this copy is where that published text remains readable. Nothing in it is this
repository's to edit.

| | |
|---|---|
| Source | `aimware-ai/aimware-backend` (private), `docs/integration-eulen.md` |
| Content revision | `83bd8258974c4738877d3fc087178ec8cde9e964` (2026-09-23; taken 2026-10-16) |
| Git blob SHA | `8e5df1b7d69a1a2d1eb77b76470be0476578ceb6` |
| Content SHA-256 | `9aec17734dc4ed3702ddee93e1ce0abf2028a8499c5cd24ed358924969991e99` (LF) |
| Size | 11,425 bytes |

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
- **Held, pending Track A's word.** `usage.window_summary` is emitted batched
  (`{window, accounts: [...]}`) rather than one event per student; `system.health_snapshot`
  carries §25.3's seven-metric snapshot rather than one `{component, status, detail}` per
  component; and `signal` may be `disposable_email`, a value not in §4's four-value enum —
  `eulen/security/abuse.py` records that same reconciliation as deferred to the sender
  (Phase 12), which has shipped. Correcting these means redesigning what Eulen emits
  (cadence, cardinality, a component vocabulary), so they are surfaced rather than
  resolved here.

**Verify the copy** — it must hash to the blob above:

```
git hash-object docs/integration-eulen.md   # 8e5df1b7d69a1a2d1eb77b76470be0476578ceb6
```

**Check whether upstream has republished or moved the file** — its commit history is the
place a successor would appear:

```
gh api 'repos/aimware-ai/aimware-backend/commits?path=docs/integration-eulen.md' --jq '.[].sha'
```

**Refresh** — `ref=` pins the revision, so this reproduces exactly the copy recorded
above; a republished successor replaces the SHA, the hashes and the citations in the same
commit:

```
gh api -H 'Accept: application/vnd.github.raw' \
  'repos/aimware-ai/aimware-backend/contents/docs/integration-eulen.md?ref=83bd8258974c4738877d3fc087178ec8cde9e964' \
  > docs/integration-eulen.md
```
