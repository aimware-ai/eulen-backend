# `AIMWARE_CONCEPT.md` — provenance

The file beside this one, `AIMWARE_CONCEPT.md`, is a **verbatim copy** of the founders'
concept document from the Track A repository (`aimware-ai/aimware-backend`). It is here so
every governing decision it carries is readable in this checkout — by an agent, an
appraisal or a CI step that has no sibling clone and no network access — without anyone
restating or excerpting it. Nothing in it is this repository's to edit.

| | |
|---|---|
| Source | `aimware-ai/aimware-backend` (private), root `AIMWARE_CONCEPT.md` |
| Commit | `a93edc9fd6e9e1cf15ff28041fb95dae046a78f4` (`main`, taken 2026-10-16) |
| Git blob SHA | `525cad6da26271dd8e47b40589e398c8f8a541de` |
| Content SHA-256 | `6f529dc1ffa9ea93ec30c1daae5dff6624b36a391154f0ab503791daace94e81` (LF) |
| Size | 54,208 bytes, 570 lines |

**The copy does not change what governs.** A founder decision governs whether or not
either document has caught up (`EULEN_BACKEND_ARCHITECTURE.md`, "Precedence"); the
authoritative copy is upstream's, and if upstream has moved past the commit above, this
file is stale, not authoritative. A submodule or a fetch-on-use tool was considered and
rejected: both need credentials or network at *use* time, which is the failure this copy
removes. `CLAUDE.md` §1 and `EULEN_BACKEND_ARCHITECTURE.md`'s companion table cite this
file.

**Verify the copy** — it must hash to the blob above:

```
git hash-object AIMWARE_CONCEPT.md   # 525cad6da26271dd8e47b40589e398c8f8a541de
```

**Check whether upstream has moved** past the pinned commit:

```
git ls-remote https://github.com/aimware-ai/aimware-backend.git main
```

**Refresh** — `ref=` pins the revision, so this reproduces exactly the copy recorded
above; to take a newer revision, replace the SHA with the new commit and update this table
and the citations in the same commit:

```
gh api -H 'Accept: application/vnd.github.raw' \
  'repos/aimware-ai/aimware-backend/contents/AIMWARE_CONCEPT.md?ref=a93edc9fd6e9e1cf15ff28041fb95dae046a78f4' \
  > AIMWARE_CONCEPT.md
```
