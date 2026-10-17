# `AIMWARE_BACKEND_ARCHITECTURE.md` — provenance

The file beside this one is a **verbatim copy** of Track A's backend architecture
specification from `aimware-ai/aimware-backend`. It is here because this repository cites
it — as the document that marks the Track A/Track B boundary, and as the source of the
`[DECIDED]` items §23, §12 and §20 read from — and a citation nobody can open is not a
citation. Nothing in it is this repository's to edit.

| | |
|---|---|
| Source | `aimware-ai/aimware-backend` (private), root `AIMWARE_BACKEND_ARCHITECTURE.md` |
| Commit | `a93edc9fd6e9e1cf15ff28041fb95dae046a78f4` (`main`, taken 2026-10-16) |
| Git blob SHA | `ca9abadc88c0f103d27285d644acb84f3775d220` |
| Content SHA-256 | `52cac07491cad4fe340eb6bc0e44558f24d53ca80b5ae91bbbf8e2ab7c064418` (LF) |
| Size | 51,518 bytes |

**The copy does not change what governs.** This document is authoritative for Track A's
system only; it does not apply to Eulen (`EULEN_BACKEND_ARCHITECTURE.md`, "Does not
apply to"), and no code, schema or domain model is shared between the two. Where Eulen's
architecture cites it, it is cited as the boundary marker and as the source of founder
decisions already carried into that document. The authoritative copy is upstream's; if
upstream has moved past the commit above, this file is stale, and upstream's current text
is what those citations track.

**Verify the copy** — it must hash to the blob above:

```
git hash-object AIMWARE_BACKEND_ARCHITECTURE.md   # ca9abadc88c0f103d27285d644acb84f3775d220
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
  'repos/aimware-ai/aimware-backend/contents/AIMWARE_BACKEND_ARCHITECTURE.md?ref=a93edc9fd6e9e1cf15ff28041fb95dae046a78f4' \
  > AIMWARE_BACKEND_ARCHITECTURE.md
```
