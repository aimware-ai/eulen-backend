# `AIMWARE_CONCEPT.md` — provenance

The file beside this one, `AIMWARE_CONCEPT.md`, is a **verbatim copy, except for one marked amendment (see "Local amendment" below),** of the founders'
concept document from the Track A repository (`aimware-ai/aimware-backend`). It is here so
every governing decision it carries is readable in this checkout — by an agent, an
appraisal or a CI step that has no sibling clone and no network access — without anyone
restating or excerpting it. Apart from that amendment, nothing in it is this repository's to edit.

| | |
|---|---|
| Source | `aimware-ai/aimware-backend` (private), root `AIMWARE_CONCEPT.md` |
| Commit | `3648dd6a484d9db73be45102c04a8111ad60b849` (`main`, taken 2026-11-06) |
| Git blob SHA (this copy, amended) | `01cb31b34c23b11d3f604fbd3bc8623f080b486a` |
| Content SHA-256 (this copy, amended) | `4c8d3e5c43af6394cc6ef503ee6d64a9bee910b69808854394955877450aac95` (LF) |
| Size (this copy, amended) | 54,799 bytes, 572 lines |
| Upstream git blob SHA at that commit | `7d3e6a120e89ae62d8432cafe3bbcce37aab6d8e` |
| Upstream content SHA-256 at that commit | `f089c72a484a08cbc5714cc3033d53595ddad33d303aad44655c5148f6f6f955` (LF) |
| Upstream size at that commit | 54,267 bytes, 570 lines |

**The copy does not change what governs.** A founder decision governs whether or not
either document has caught up (`EULEN_BACKEND_ARCHITECTURE.md`, "Precedence"); the
authoritative copy is upstream's, and if upstream has moved past the commit above, this
file is stale, not authoritative. A submodule or a fetch-on-use tool was considered and
rejected: both need credentials or network at *use* time, which is the failure this copy
removes. `CLAUDE.md` §1 and `EULEN_BACKEND_ARCHITECTURE.md`'s companion table cite this
file.

**Where it has already been superseded — recorded here because the copy is not this
repository's to edit.** §4.9.1's plan names and prices (Mach $10, Escape $30) were superseded on
2026-11-08 by Plus $20 and Pro $60, with Idle a one-time allowance (`EULEN_BACKEND_ARCHITECTURE.md`
§32.107). §4.4.3 ("Data layer: Supabase and Tinybird are retained as the
backing infrastructure") and §4.5.3 ("built directly on the already-committed Supabase
Postgres instance") name Supabase as the data layer. **That was superseded on 2026-10-06:**
the primary store is Railway Postgres (the pgvector template, over its private network),
and Supabase is the identity provider only — self-hosted Supabase Auth behind the
§32.4 interface. The memory layer moved with it: §4.5.3's persistence mechanism is built
on the committed Postgres (`EULEN_BACKEND_ARCHITECTURE.md` §11.1,
`EULEN_MEMORY_ARCHITECTURE.md`). The governing statement is `EULEN_BACKEND_ARCHITECTURE.md`
§32.67 (platform portability — no exclusive hosting dependency) and its "Precedence"
table.

The pinned bytes above are unchanged from `3648dd6` except for the one amendment recorded
below: the upstream blob stays recorded in the table, and the divergence on Supabase is
stated in this note — not by an edit to the copy. A refresh of the pin from upstream that picks up the same
correction makes this paragraph historical; until then, read the two lines named above as
superseded rather than as decisions.

§4.13's frontend line ("**shadcn/ui** as the exclusive component library — **no native/raw
HTML elements**; every UI element is a customized shadcn/ui component") and the "shadcn/ui" in
§4.12's stage-1 technology cell ("TypeScript + Vite + shadcn/ui") were **superseded on
2026-12-04** by a founder decision given in `eulen-frontend`. TypeScript and Vite are unchanged.
Eulen's web components are its own: React components built in the frontend repository on Base UI
(`@base-ui/react`, the only headless primitive layer, used wherever a component needs focus,
keyboard, ARIA or positioning behaviour) and plain elements where none is needed, styled with
plain CSS over CSS custom-property design tokens. Native HTML elements are used wherever they
carry the right semantics; Base UI itself renders native elements. shadcn/ui is not installed:
its official registry remains a source a component may be generated or ported from, and a
generated shadcn/ui component may replace a hand-built one only when it demonstrably achieves
equivalent visual, sensory and experiential quality. Tailwind CSS is not used. The decision is
recorded in `eulen-frontend`'s `FRONTEND_TECH_STACK.md` §2, §3.3 and §9.1, and here in
`EULEN_BACKEND_ARCHITECTURE.md` §33.4. As with Supabase, the copy is not edited: until a refresh
of the pin picks up the same change, read those two statements as superseded rather than as
decisions.

**Local amendment (2026-10-20).** §4.5.3 carries one added paragraph, marked
`[DECIDED — revisitable]`, recording the Founder's clarification of 2026-10-20 that the
memory-mechanism decision (no new database, no third-party memory framework) is revisitable
on proven benefit by Founder decision. The decision's content is unchanged and nothing else
in the file differs from upstream at `3648dd6`. Upstream's copy does not carry the paragraph;
a refresh that replaces this file drops it unless upstream carries it too, so the
2026-11-06 refresh re-applied it in the same place.

**Verify the copy** — it must hash to the amended blob above:

```
git hash-object AIMWARE_CONCEPT.md   # 01cb31b34c23b11d3f604fbd3bc8623f080b486a
```

**Check whether upstream has moved** past the pinned commit:

```
git ls-remote https://github.com/aimware-ai/aimware-backend.git main
```

**Refresh** — `ref=` pins the revision, so this reproduces exactly the upstream copy
recorded above (blob `7d3e6a120e89ae62d8432cafe3bbcce37aab6d8e`, without the local amendment); to take a newer revision, replace the SHA with the new commit and update this table
and the citations in the same commit:

```
gh api -H 'Accept: application/vnd.github.raw' \
  'repos/aimware-ai/aimware-backend/contents/AIMWARE_CONCEPT.md?ref=3648dd6a484d9db73be45102c04a8111ad60b849' \
  > AIMWARE_CONCEPT.md
```
