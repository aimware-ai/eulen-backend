# `AIMWARE_CONCEPT.md` — provenance

**This repository's `AIMWARE_CONCEPT.md` is the original for Eulen.** Its §4 (Eulen's design), §5
(future scope) and §6 (glossary) exist nowhere else. `aimware-ai/aimware-backend` used to hold the
authoritative copy; on 2026-12-23 the founders moved Eulen's design out of it
([PR 15](https://github.com/aimware-ai/aimware-backend/pull/15)), and that repository's §4 now
points here.

**Never refresh this file from `aimware-backend`.** Its version no longer contains the design, so a
refresh would delete it.

§1–§3 (the company, the roadmap and the marketing site) belong to `aimware-backend`. They are kept
here for context, and where the two differ, that repository's text governs.

| | |
|---|---|
| Taken from | `aimware-ai/aimware-backend` (private), at `3648dd6a484d9db73be45102c04a8111ad60b849`, the last commit there to change the full text |
| Git blob SHA there | `7d3e6a120e89ae62d8432cafe3bbcce37aab6d8e` |
| Git blob SHA here, with the amendment below | `01cb31b34c23b11d3f604fbd3bc8623f080b486a` |

**The text is the founders', and is edited only by founder decision.** When a later decision
supersedes part of it, record that here and in `EULEN_BACKEND_ARCHITECTURE.md`, and leave the text
as it is. A founder decision governs whether or not either document has caught up
(`EULEN_BACKEND_ARCHITECTURE.md`, "Precedence").

## Already superseded

Read these statements as history, not as decisions.

- **Plan names and prices (§4.9.1).** Mach at $10 and Escape at $30 became Plus, Pro and Max, and
  Idle became one free session (`EULEN_BACKEND_ARCHITECTURE.md` §32.107, §32.109, §32.110).
- **Supabase as the data layer (§4.4.3, §4.5.3), superseded 2026-10-06.** The primary store is
  Railway Postgres (the pgvector template, over its private network), and the memory layer is built
  on it (§11.1, `EULEN_MEMORY_ARCHITECTURE.md`). Supabase is the identity provider only:
  self-hosted Supabase Auth behind the §32.4 interface. The governing statement is
  `EULEN_BACKEND_ARCHITECTURE.md` §32.67 and its "Precedence" table.
- **shadcn/ui as the exclusive component library, with no native elements (§4.12, §4.13),
  superseded 2026-12-04** by a founder decision given in `eulen-frontend`. TypeScript and Vite are
  unchanged. Eulen's web components are its own: React on Base UI (`@base-ui/react`, the only
  headless primitive layer, used wherever a component needs focus, keyboard, ARIA or positioning
  behaviour) and plain elements where none is needed, styled with plain CSS over CSS
  custom-property design tokens. Native HTML elements are used wherever they carry the right
  semantics. shadcn/ui is not installed: its official registry remains a source a component may be
  generated or ported from, and a generated component may replace a hand-built one only when it
  demonstrably achieves equivalent visual, sensory and experiential quality. Tailwind CSS is not
  used. The decision is recorded in `eulen-frontend`'s `FRONTEND_TECH_STACK.md` §2, §3.3 and §9.1,
  and in `EULEN_BACKEND_ARCHITECTURE.md` §33.4.
- **Exhaustion behaviour (§4.8.3), made specific 2026-12-29** by a founder decision. "On hitting a
  limit: hard block" is a block on starting: an action starts while both windows have something
  left, runs to its end and is charged what it cost, which can take a window below zero, and
  nothing more starts until the refill has covered the deficit. Purchased credits still let an
  action start past a spent window (`EULEN_BACKEND_ARCHITECTURE.md` §32.155).
- **Stripe as the sole payment processor (§4.9.4), superseded 2026-12-31** by a founder decision.
  Dodo Payments is supported beside Stripe, each in full, and a deployment uses exactly one of the
  two, named by `BILLING_PROVIDER`. "No MENA/regional-specific payment rails are required" stands
  (`EULEN_BACKEND_ARCHITECTURE.md` §19.1, §32.158).

This list is not complete: `EULEN_BACKEND_ARCHITECTURE.md` marks each supersession where it applies.

## Amendment

**2026-10-20.** §4.5.3 carries one added paragraph, marked `[DECIDED — revisitable]`: the founder's
clarification that the memory-mechanism decision (no new database, no third-party memory framework)
is revisitable on proven benefit by Founder decision. Nothing else differs from the text at
`3648dd6`.

## Verify

```
git hash-object AIMWARE_CONCEPT.md   # 01cb31b34c23b11d3f604fbd3bc8623f080b486a
```
