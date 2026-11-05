# Group 4 — `pdfcn` and `opendataloader-pdf`

Technical due-diligence for Eulen (Track B). Research only; no implementation
implied. Evidence tags used throughout:

- **[VERIFIED]** — I opened and read the cited file/API response and confirmed it.
- **[INFERRED]** — a defensible conclusion from verified evidence, but not stated
  anywhere directly.
- **[SPECULATIVE]** — plausible, untested, would need an experiment.

Everything cited by file path was read from the actual repository at the commit
current on 2026-08-20. Local clone paths are omitted; paths are repo-relative.

**Headline correction before anything else:** the two repositories are not the
two halves of one story. `pdfcn` is a **PDF *generator*** (React → PDF bytes),
not a viewer, not an annotator, and not a parser. `opendataloader-pdf` is a
**PDF *parser*** and accessibility auto-tagger. Neither one covers Eulen's
in-app PDF *reading* surface. That gap is filled by a third project found during
the complementary sweep — `@anaralabs/lector` — which turns out to be the single
highest-value finding in this group (§3.2.1, §4).

---

## 1. Repo 1 — `shadcn-labs/pdfcn`

### 1.1 Identity and health [VERIFIED]

Via `GET https://api.github.com/repos/shadcn-labs/pdfcn`:

| Field | Value |
|---|---|
| Full name | `shadcn-labs/pdfcn` |
| Description | "Beautiful pdf components, built on Takumi and Forme. 100% Free, Zero config, one command setup." |
| License | MIT (`GET /repos/.../license` → `spdx_id: MIT`) |
| Primary language | TypeScript |
| Stars / forks | 777 / 34 |
| **Watchers (`subscribers_count`)** | **1** |
| Open issues | 1 |
| Created | **2026-08-11** |
| Last push | 2026-08-18 |
| Commits on `main` | 73 |
| Repo size | 4,475 KB |

**The repo is nine days old.** 777 stars against 1 watcher and 73 commits is a
launch-spike shape, not an adoption shape. There is no published npm package —
`package.json` declares `"name": "pdfcn", "version": "0.1.0", "private": true`
[VERIFIED, `package.json`]. Distribution is entirely via the shadcn registry CLI.

**`shadcn-labs` is not the official shadcn/ui organisation.** Via
`GET /orgs/shadcn-labs`: an org named "Shadcn Labs", created **2026-04-21**,
described as *"Pushing the limits of shadcn/ui ecosystem."*, 20 public repos,
blog `shadcn-labs.com`. The canonical org is `shadcn-ui`. Treating `pdfcn` as
first-party shadcn tooling would be a factual error. [VERIFIED]

Sibling repos in the same org, with star counts, are relevant context for
Eulen's Writer (§4.3 of `EULEN_UX_BLUEPRINT.md` — three sub-editors): `termcn`
(1077), `agentcn` (439), `emailcn` (178), `ogimagecn` (148), `framecn` (124),
`shadcn-cssinjs` (46), `mcpcn` (38), **`editorcn` (38)**, `startercn` (27),
`skills` (16), **`slidecn` (3)**. `editorcn` and `slidecn` map onto Writer's
document canvas and slide sub-editor by name, but at 38 and 3 stars they are
reference material at best. [VERIFIED]

### 1.2 What it actually is [VERIFIED]

From `README.md`, verbatim:

> Free & open-source, ready-to-use, customizable PDF components for React.
> Copy, paste, and ship. Built on [Takumi] and [Forme], works seamlessly with
> [shadcn/ui].

Features listed: *"Two rendering bases — Generate PDFs with Takumi or Forme"*,
*"shadcn/ui compatible — Uses the same registry format and CLI workflow"*,
*"Components and blocks — Tables, forms, charts, invoices, reports, and more"*.

So: a **declarative document-authoring component library that emits PDF bytes**.
The closest well-known analogue is `@react-pdf/renderer`, packaged as a shadcn
registry instead of an npm dependency.

**It contains no PDF viewer, no PDF parser, and no annotation layer.**
[VERIFIED — see §1.7.]

### 1.3 Repository architecture [VERIFIED]

The repo is a Next.js 16.3 documentation site (fumadocs-mdx) wrapped around a
shadcn registry. The parts that matter:

```
registry.json                    # shadcn registry manifest, $schema = ui.shadcn.com/schema/registry.json
registry/bases.ts                # the two renderer "bases"
registry/config.ts               # zod schema: { base, theme }
registry/themes/{9 themes}.ts    # blueprint, corporate, elegant, executive, forest,
                                 #   minimal, modern, professional, vivid
registry/themes/primitives.ts
registry/types/pdf-components.ts
registry/types/pdf-themes.ts     # the whole token system
registry/bases/takumi/           # 24 components, 10 blocks, lib/, registry.ts
registry/bases/forme/            # identical surface, different renderer
public/r/{takumi,forme}/*.json   # built registry items served by the docs site
components/pdf-preview.tsx       # docs-only preview
components/playground/           # docs-only live playground (worker + eval + inspector)
app/api/pdf/{takumi,forme}/route.tsx  # server-side render endpoints
```

**Dual-base design.** `registry/bases.ts` declares exactly two bases [VERIFIED,
verbatim]:

```ts
export const BASES = [
  { ...takumiRegistryBase,
    dependencies: ["takumi-pdf", "@takumi-rs/helpers"],
    description: "Paged selectable-text PDF from JSX/Tailwind via Takumi WASM — preview with react-pdf.",
    title: "Takumi", type: "registry:style" as const },
  { ...formeRegistryBase,
    dependencies: ["@formepdf/react", "@formepdf/core"],
    description: "React PDF components rendered with Forme's WASM layout engine — browser and server.",
    title: "Forme", type: "registry:style" as const },
] as const;
export const DEFAULT_BASE = BASES[0].name;   // takumi
```

Both bases expose an **identical component API** — the same 24 component names,
the same props, the same theme object — over two different WASM renderers. That
symmetry is the single most interesting design decision in the repo (§1.9).

**Component inventory (24 per base)** [VERIFIED from
`registry/bases/*/components/`]: `alert`, `badge`, `card`, `data-table`,
`divider`, `form`, `graph`, `heading`, `keep-together`, `key-value`, `link`,
`list`, `page-break`, `page-footer`, `page-header`, `page-number`, `pdf-image`,
`qrcode`, `section`, `signature`, `stack`, `table`, `text`, `watermark`, plus
`theme-provider.tsx`. **Blocks (10 per base):** `invoice-{classic, consultant,
corporate, creative, minimal, modern}`, `report-{financial, marketing,
operations, security}`.

**Install shape** [VERIFIED, `content/docs/(root)/installation.mdx` and
`registry.json`]:

```bash
npx shadcn@latest add @pdfcn/takumi/text     # or @pdfcn/forme/text
```

Registry items declare `registryDependencies: ["@pdfcn/takumi/utils"]` and
retarget files into the consuming app: `registry/bases/takumi/components/alert/alert.tsx`
→ `components/pdf/alert/alert.tsx`; `lib/pdf-primitives.tsx`,
`lib/resolve-color.ts`, `components/pdf/theme-provider.tsx`. This is textbook
shadcn CLI mechanics — same `$schema`, same `registry:ui` / `registry:lib` /
`registry:component` types, same `components.json` conventions
(`"style": "new-york"`, `"baseColor": "neutral"`, `"iconLibrary": "lucide"`).
[VERIFIED, `components.json`]

### 1.4 The primitive layer — the genuinely reusable engineering [VERIFIED]

`registry/bases/takumi/lib/pdf-primitives.tsx` is where the real work is. It
exports `StyleSheet.create`, `View`, `Text`, `Image`, `Link`, `Document`, `Page`
— an `@react-pdf/renderer`-shaped API implemented as a shim over Takumi's
JSX/CSS input.

The load-bearing detail, verbatim from the file's own comment:

```ts
/**
 * pdfcn's shared component tokens follow the PDF convention of using points.
 * Takumi follows browser CSS instead, where numeric lengths are pixels at
 * 96 DPI. Converting at the primitive boundary keeps the public component API
 * and the generated document's physical measurements aligned with Forme.
 */
export const PDF_POINT_TO_CSS_PIXEL = 96 / 72;
```

It then carries a hand-maintained `POINT_LENGTH_PROPERTIES` set of ~60 CSS
property names (`fontSize`, `padding*`, `margin*`, `border*Width`, `borderRadius`,
`gap`, `letterSpacing`, `textIndent`, `inset*`, logical properties, …) and
converts only those numerically. `normalizeTakumiStyle` additionally expands
React-Native-style `marginHorizontal` / `paddingVertical` shorthands and
back-fills `borderStyle: "solid"` whenever a border width is set without one.

Pagination control maps onto CSS fragmentation:

| pdfcn prop | Emitted style |
|---|---|
| `break` | `breakBefore: "page"` |
| `wrap={false}` | `breakInside: "avoid"` |
| `fixed` | `position: "fixed"` |

**This unit-boundary discipline is the transferable idea**, not the invoice
templates (§1.9).

### 1.5 The theme token system [VERIFIED, `registry/types/pdf-themes.ts`]

A three-tier token model, structurally parallel to a shadcn/Tailwind theme but
expressed in **points**:

- `PrimitiveTokens` — `typography`, `spacing`, `fontWeights`, `lineHeights`,
  `borderRadius` (`none: 0pt, sm: 2pt, md: 4pt, lg: 8pt, full: 9999pt`),
  `letterSpacing` (`tight: -0.025em … wider: 0.05em`).
- `ColorTokens` — `foreground`, `background`, `muted`, `mutedForeground`,
  `primary`, `primaryForeground`, `border`, `accent`, `destructive`, `success`,
  `warning`, `info`. Same naming as shadcn's CSS variables.
- `TypographyTokens` — `body.{fontFamily, fontSize, lineHeight}` and
  `heading.{fontFamily, fontWeight, lineHeight, fontSize.h1..h6}`.
- `SpacingTokens` — `page.{marginTop, marginRight, marginBottom, marginLeft}`,
  `sectionGap`, `paragraphGap`, `componentGap`.
- `PageTokens` — `size: "A4" | "LETTER" | "LEGAL"`, `orientation`.

Two constraints stated in the file's own doc comments, verbatim:

> `react-pdf` supports hex, rgb(), and hsl() — but NOT oklch.

> Since React Context doesn't work in `@react-pdf/renderer`, the theme is a
> plain TypeScript object imported directly by components.

Both statements are about `@react-pdf/renderer`, which pdfcn does not use —
see §1.8. The **oklch exclusion is nevertheless a real integration friction for
Eulen if the design system is oklch-based**: PDF colour values would need a
conversion step at the theme boundary. [VERIFIED constraint text; applicability
INFERRED.]

### 1.6 The two rendering engines, verified upstream

**Takumi** — `kane50613/takumi` [VERIFIED via GitHub API and raw source]:

- 2,841 stars, Rust, created 2025-06-01, last push 2026-08-19, MIT OR Apache-2.0.
- `takumi-core/Cargo.toml` deps: **`parley`** (text layout), **`taffy`**
  (flexbox/grid), **`skrifa`**, `cssparser`, `selectors`, `tiny-skia`, `kurbo`.
- `takumi-pdf/Cargo.toml` description, verbatim: *"Vector PDF output backend for
  takumi. **Emits selectable, searchable text with embedded subset fonts.**"*
  Deps: `pdf-writer`, `write-fonts`, `skrifa`, `xmp-writer`, `flate2`.
- `takumi-pdf/src/krilla/mod.rs` header, verbatim:
  *"Vendored from krilla 0.8.2 (https://github.com/LaurenzV/krilla, MIT OR
  Apache-2.0), stripped of the `pdf`, `simple-text`, `comemo` and `rayon`
  features."* — i.e. the PDF writer is the Typst-ecosystem krilla stack, vendored.
- npm `takumi-pdf` latest **0.11.1**, *created 2026-08-01*, 28 versions.

**Forme** — [VERIFIED] npm `@formepdf/react` 0.11.0 declares
`repository: git+https://github.com/formepdf/forme.git`. That URL **301-redirects**
(`GET /repos/formepdf/forme` → `{"message": "Moved Permanently", "url": ".../repositories/1160410096"}`)
to **`danmolitor/forme`** — 155 stars, Rust, created 2026-02-17, description
*"PDF generation with JSX. Page breaks that actually work."* The rename is not
reflected in pdfcn's README or in the npm metadata. Minor, but it is the kind of
staleness that matters when you are betting a production export path on a
three-month-old dependency.

**Maturity read:** Eulen's PDF export path would sit on a 9-day-old registry
over a 3-week-old npm package (`takumi-pdf`) over a vendored copy of a 0.8.x
Rust crate — or over a 6-month-old, 155-star alternative. That is not a
production-grade dependency chain by the standard set in `CLAUDE.md` §6.3
("production-grade, dependency-first"). [INFERRED]

### 1.7 RTL and Arabic — the disqualifying finding [VERIFIED]

I grepped the entire pdfcn tree (`*.ts`, `*.tsx`, `*.mdx`, `*.css`, `*.json`,
excluding `pnpm-lock.yaml`) for `rtl|bidi|arabic|dir=|writingMode|direction:|noto|unicode`.

**Every single hit is a false positive**: `flexDirection: "row"|"column"` in
example and block files, and one `direction: "previous" | "next"` parameter in
`components/docs-keyboard-shortcuts.tsx:22`. There is **no RTL support, no bidi
handling, no Arabic font, and no `direction` styling anywhere in pdfcn.**

Compounding this: the theme system's documented `fontFamily` examples are
`'Helvetica'`, `'Times-Roman'`, `'Courier'` (`registry/types/pdf-themes.ts`) —
the PDF base-14 fonts, none of which have Arabic coverage. A pdfcn-generated
document containing Arabic would, absent an explicitly registered Arabic font,
produce missing glyphs.

**Upstream is better but unproven for Arabic.** In `kane50613/takumi`:

- `takumi/tests/fixtures/rtl.rs` exists and contains `test_direction_flex_row`
  and `test_direction_grid`, both exercising
  `StyleDeclaration::direction(Direction::Rtl)` against `Display::Flex` and
  `Display::Grid`. **[VERIFIED]** — but the test nodes are
  `Node::text(format!("Node {i}"))`, i.e. **Latin text**. These fixtures verify
  *box/flow direction*, not bidi text reordering and not Arabic glyph shaping.
- The repo ships SIL Arabic webfonts:
  `assets/fonts/sil/scheherazade-new-v17-arabic-{regular,500,600,700}.woff2`
  **[VERIFIED from the tree listing]**. Their presence implies Arabic rendering
  is exercised somewhere in the Rust test suite. **[INFERRED]**
- `takumi-core` depends on `parley`, which implements the Unicode Bidirectional
  Algorithm and complex-script shaping. **[INFERRED from the dependency — I did
  not read parley's source or any Arabic-shaping test in takumi.]**

**Net:** Arabic PDF export through pdfcn is unverified and would require
(a) registering an Arabic font family with the Takumi renderer, (b) adding
`direction: rtl` plumbing that pdfcn does not have, and (c) an actual visual
regression test on shaped Arabic text. Given Eulen's MVP requires full RTL
(`AIMWARE_CONCEPT.md` §4.8 carry-forward in `CLAUDE.md` §4.8), this is a
first-order gap, not a polish item.

> This also touches the **[OPEN] Arabic-academic-source gap** noted in the
> briefing: nothing in pdfcn or its engines addresses it, and nothing here
> should be read as closing it.

### 1.8 Provenance smell — comments describe a renderer that isn't used [INFERRED]

Four independent signals:

1. `registry/bases/{takumi,forme}/components/graph/graph.tsx:858-892` documents
   itself against `@react-pdf/renderer`: *"natively inside react-pdf documents
   using SVG primitives"*, *"react-pdf's built-in SVG support (`<Svg>`, `<Rect>`,
   `<Path>`, `<Line>`, etc.)"*, *"SVG Text inside charts uses SVG font attributes
   (not react-pdf StyleSheet fonts)"*.
2. `registry/bases/{takumi,forme}/components/pdf-image/pdf-image.tsx:105` raises
   a runtime error whose text is: *"react-pdf supports: JPEG, PNG, GIF (first
   frame), BMP, SVG. Convert to PNG or JPEG before use."* — a constraint of a
   renderer neither base uses.
3. `registry/types/pdf-themes.ts:231` asserts *"React Context doesn't work in
   @react-pdf/renderer"* — while the repo ships `theme-provider.tsx` exporting a
   working `PdfcnThemeProvider` React context.
4. An independently-published library, **PDFx** (Akash Pise,
   `pdfx.akashpise.dev`), describes itself as a *"Free, open-source React PDF
   component library inspired by shadcn/ui's copy-paste philosophy"*, *"Built on
   `@react-pdf/renderer`"*, with *"24+ production-ready components including
   Table, Graph (bar/line/pie), QRCode, Badge, Card, Heading, Watermark, Form
   (fillable)"* — the same count and the same distinctive component set as pdfcn.
   [VERIFIED via WebFetch of `allshadcn.com/components/pdfx/`.]

**Conclusion [INFERRED]:** pdfcn's registry looks like a port of a
`@react-pdf/renderer`-based library onto Takumi/Forme, with stale comments and
at least one stale user-facing error string left behind. Practical consequence:
**the inline documentation cannot be trusted as a description of the shipped
renderer's actual constraints.** Anyone integrating must verify behaviour
empirically rather than reading the comments.

### 1.9 Standalone value extraction — what's worth taking

**(a) `components/playground/inspect-pdf.ts` — a zero-dependency PDF triage
function.** [VERIFIED, read in full, ~115 lines.]

```ts
export interface PdfInspection {
  pages: number;
  standards: string[];        // e.g. ["PDF/A-2b", "PDF/UA-1"]
  tagged: boolean;
  title?: string;
  authors?: string[];
  created?: string;
  bookmarks: Bookmark[];      // { title, depth }
  attachments: { name: string; description?: string }[];
}
export const inspectPdf = (bytes: Uint8Array): PdfInspection => { ... }
```

How it works: decodes the bytes as `latin1`, splits on `endobj`, then
regex-mines:

- **Page count** — `/\/Type\s*\/Page[^s]/g` occurrences.
- **Tagged** — `text.includes("/StructTreeRoot")`.
- **Standards** — XMP block `<x:xmpmeta>…</x:xmpmeta>`, reading `pdfaid:part` +
  `pdfaid:conformance` → `PDF/A-2b`, and `pdfuaid:part` → `PDF/UA-1`.
- **Outline tree** — locates `/Type /Outlines`, then walks `/First` and `/Next`
  indirect references (`(\d+)\s+0\s+R`) recursively, tracking depth, capped at
  500 nodes.
- **Embedded attachments** — objects containing `/Filespec`, reading `/F` (name)
  and `/Desc`.
- Handles both literal `(…)` and hex `<…>` PDF strings, strips the UTF-16 BOM,
  and re-decodes as UTF-8.

**Hard limitation [VERIFIED by reading the implementation]:** it is pure regex
over raw bytes with no decompression. Anything inside a compressed object stream
(`/ObjStm`) or a cross-reference stream — standard since PDF 1.5 and near
universal in modern academic PDFs — is invisible to it. So it is a **fast
heuristic pre-flight, not a parser**. Used as such it is genuinely useful:
milliseconds, no JVM, no Python deps, runs in a browser or a Worker.

**(b) The off-main-thread render architecture.** [VERIFIED,
`components/playground/{use-render-worker.ts, worker.ts, evaluate.ts, schema.ts}`.]
`use-render-worker.ts` spawns `new Worker(new URL("worker.ts", import.meta.url), { type: "module" })`;
every message crossing the boundary is validated with a zod schema
(`messageSchema.parse(event.data)`); the finished PDF is returned via
`self.postMessage(msg, { transfer: [pdfBytes.buffer] })` — zero-copy transfer of
the ArrayBuffer. The WASM module and image assets are lazily initialised once
and memoised (`wasmReady ??= …`, `imagesReady ??= …`). This is a clean,
copyable pattern for any browser-side PDF work in Eulen.

**(c) The dual-base abstraction.** One component API, two swappable renderers,
selected by a `zod`-validated config (`registry/config.ts`:
`registryConfigSchema = z.object({ base: z.enum(BASE_NAMES).default(DEFAULT_BASE), theme: z.enum(THEME_NAMES).default("professional") })`).
As a design pattern for Eulen's export layer — keep the document model renderer-
agnostic so the PDF backend can be swapped without touching document code — this
is worth more than any of the shipped components.

### 1.10 Security surface

- **`components/playground/evaluate.ts` — do not copy.** [VERIFIED] It transpiles
  arbitrary user-supplied TSX with `sucrase` and executes it via
  `new Function("exports", "React", transformCode(code))(exports, react)`. It is
  *mitigated* by running inside a module Web Worker (no DOM, no
  `window`) with a zod-validated message boundary, and the exported shape is
  validated (`z.object({ default: z.function(), options: optionsSchema })`). It
  is still same-origin arbitrary code execution and exists purely to power a
  docs playground. Eulen has no equivalent requirement.
- **`assertPdfHasPages`** (`components/pdf-preview.tsx`) — a `/Count\s+(\d+)/`
  regex guard that throws if the renderer produced a zero-page document. A
  cheap, sensible post-render sanity check worth mirroring in any export path.
- **Preview via native browser viewer.** `components/pdf-preview.tsx` renders
  `<iframe src={`${blobUrl}#toolbar=1&navpanes=0`}>`; `components/playground/output-panel.tsx`
  renders `<object data={url} type="application/pdf">`. Both delegate to the
  browser's built-in PDF viewer. For **untrusted user uploads** (Eulen's Library
  holds student-uploaded scans and PDFs) this is the wrong default — it hands the
  file to a viewer that will execute embedded JavaScript, follow `/OpenAction`,
  and resolve remote resources. Eulen's viewer must be a controlled pdf.js
  instance, not a native embed. [VERIFIED that pdfcn does this; applicability
  INFERRED.]

### 1.11 Blind spots

- **No viewer, no parser, no annotation.** [VERIFIED] `react-pdf@^10.4.1` and
  `pdfjs-dist@5.4.296` are declared in `package.json` but a grep for
  `from "react-pdf"` / `from "pdfjs-dist` / `require("react-pdf` across all
  `*.ts` / `*.tsx` returns **zero import sites**. They are unused declarations.
  The `bases.ts` description string *"preview with react-pdf"* is inaccurate
  about the repo's own behaviour.
- **No RTL / no Arabic** (§1.7).
- **No accessibility output.** pdfcn generates untagged PDFs; `inspect-pdf.ts`
  can *detect* `/StructTreeRoot` but nothing in the registry *produces* one.
  Contrast with `opendataloader-pdf`, which auto-tags (§2).
- **No streaming / no server story for a Python backend.** Server-side rendering
  exists only as a Next.js route (`app/api/pdf/takumi/route.tsx` calls
  `render(<Demo />, opts)` from `takumi-pdf/next` and returns
  `new Response(Buffer.from(pdf), { "Content-Type": "application/pdf" })`).
  Eulen's backend is Python + FastAPI (`CLAUDE.md` §4.7). Server-side pdfcn
  export therefore requires a Node sidecar service; the alternative is
  browser-side generation, which puts the WASM download and CPU cost on the
  student's device.
- **Fonts and images are caller-supplied buffers.** `render(element, { images: { sources: [{ data, src }] } })`
  — every image must be pre-fetched into an `ArrayBuffer` by the caller
  (`components/pdf-preview.tsx` `loadPreviewLogo`). Fine, but it means an export
  pipeline must resolve and fetch every asset itself.

### 1.12 Applicability to Eulen, by subsystem

Only subsystems with real relevance are listed.

| Subsystem | Relevance | Assessment |
|---|---|---|
| **Writer — document canvas → PDF export** (`EULEN_UX_BLUEPRINT.md` §4.3, §13.1) | **Direct, moderate** | pdfcn's `Document`/`Page`/`Text`/`View`/`Table`/`List`/`Heading` primitives are the right *shape* for turning Writer's rich-text model into a PDF. But the components themselves are invoice/report-shaped, not prose-shaped: there is no paragraph-flow component, no footnote component, no bibliography component, no math. Eulen would use ~5 of 24 components. |
| **Writer — slide sub-editor → PDF export** (§13.1: slides export to PDF and PPTX) | **Indirect** | `Page` + `size`/`landscape` options cover slide-shaped pages. PPTX is entirely out of scope here. |
| **Writer — spreadsheet → PDF** | **Weak** | `data-table` / `table` exist but CSV/XLSX (the actual §13.1 spreadsheet exports) are unrelated. |
| **Council synthesis export → DOCX/PDF** (§13.1) | **Indirect** | Same PDF path as Writer prose. DOCX unaddressed. |
| **Library — in-app PDF reading/annotation** (§4.2) | **None** | pdfcn has no viewer. This is the largest mismatch against the assignment's hypothesis. |
| **Retrieval / Document processing** | **None** | pdfcn does not parse PDFs. `inspect-pdf.ts` is the one exception, and only as a pre-flight heuristic. |
| **Attachments ingestion gate** (`CLAUDE.md` §4.5) | **Small but real** | `inspect-pdf.ts` gives a sub-millisecond triage on upload: page count for size/cost budgeting, `tagged` as a quality signal, `attachments[]` as a **security signal** (a PDF carrying embedded `/Filespec` files is worth flagging). Does **not** resolve the **[OPEN]** attachment-type allowlist — it only informs it. |
| **Security / prompt-injection defence** | **Cautionary only** | pdfcn's native-viewer embed is the pattern to avoid; its Worker isolation is the pattern to copy. |
| Model / Agent performance, Search, Web Search, Deep Research, Chat harness, Memory | **None** | No relevance. |

### 1.13 Concrete opportunities — disposition, effort, impact

| # | Opportunity | Disposition | Effort | Impact | Cost-efficiency |
|---|---|---|---|---|---|
| 1.13.1 | Port `inspect-pdf.ts` into the attachment/Library ingestion gate as a pre-flight triage (page count, tagged, PDF/A-UA, outline, embedded-file flag) | **Adapt as code** — copy the ~115 lines, MIT, then add a documented note that `/ObjStm` content is invisible | ~0.5 day + tests | Medium — cheap cost/quality signal before an expensive parse; embedded-file detection is a genuine security win | **High** |
| 1.13.2 | Adopt the point↔pixel boundary discipline (`PDF_POINT_TO_CSS_PIXEL`, an explicit length-property allowlist) in any Eulen PDF export layer | **Adapt as idea** | ~1 day when the export layer is built | Medium — this class of bug (silently wrong physical dimensions) is expensive to find late | **High** |
| 1.13.3 | Adopt the Worker + zod-validated message boundary + transferable `ArrayBuffer` pattern for any browser-side PDF render/parse | **Adapt as idea** | ~1 day | Medium-high — keeps the Writer UI responsive during export of a long document | **High** |
| 1.13.4 | Adopt the dual-base abstraction: keep Eulen's document model renderer-agnostic behind one primitive API | **Adapt as idea** | Design-time, ~0 marginal | High — protects the export path from a 3-week-old dependency going stale | **Very high** |
| 1.13.5 | Use pdfcn as the actual Writer→PDF export renderer | **Test experimentally, do not adopt yet** — gated on an Arabic/RTL proof and a Node-sidecar decision | ~1 week for a real spike (Arabic font registration, shaped-text visual diff, sidecar vs. browser render) | High if it works, but currently unproven | **Low today; re-evaluate in 2–3 quarters** |
| 1.13.6 | Adopt pdfcn's invoice/report *blocks* | **Retain as reference only** | — | None — Eulen bills through Stripe and produces no invoices from its own document engine | — |
| 1.13.7 | Track `takumi` (2.8k★, parley + krilla, selectable-text vector PDF) independently of pdfcn | **Retain as reference** — it is the more durable asset of the two | — | Medium | **High** |

---

## 2. Repo 2 — `opendataloader-project/opendataloader-pdf`

### 2.1 Identity and health [VERIFIED]

Via `GET https://api.github.com/repos/opendataloader-project/opendataloader-pdf`:

| Field | Value |
|---|---|
| Description | "PDF Parser for AI-ready data. Automate PDF accessibility. Open-source." |
| License | **Apache-2.0** |
| Primary language | **Java** |
| Stars / forks | **28,580 / 2,727** |
| Watchers (`subscribers_count`) | 111 |
| Open issues | 77 |
| Created | 2025-05-13 |
| Last push | 2026-08-18 |
| Repo size | 87,864 KB |
| PyPI `opendataloader-pdf` | **2.5.1**, 68 releases, `requires_python >=3.10` |
| npm `@opendataloader/pdf` | **2.5.1**, Apache-2.0, created 2025-09-15 |
| Maven | `org.opendataloader:opendataloader-pdf-core` |

**Corporate backing [VERIFIED]:** every source file carries
`Copyright 2025-2026 Hancom Inc.`; the PyPI author email is
`open.dataloader@hancom.com`. Hancom is the Korean office-software company. The
README's roadmap positions "Hancom Data Loader" (a paid enterprise product) as a
Q2–Q3 2026 hybrid backend, and PDF/UA export + "Accessibility Studio" as
enterprise add-ons. **This is an open-core project with a commercial upsell**,
not a neutral community library. The Apache-2.0 core is genuinely
Apache-2.0 — but the roadmap is set by a vendor whose incentive is to move the
best capability behind the enterprise line. [VERIFIED facts; strategic read
INFERRED.]

**One health caveat, stated plainly:** 28,580 stars against 111 watchers is a
~257:1 ratio. Healthy projects of this size typically sit nearer 20–40:1. I could
not complete a contributor-count check (GitHub API rate limit). I make no claim
about *why* the ratio is what it is — but **star count should not be used as a
maturity signal for this repo.** The maturity evidence that *is* solid is
elsewhere: 68 PyPI releases, three language SDKs, a published JSON Schema, a
documented benchmark repo, and internal experiment logs with real failure data
(§2.6). Those are what justify taking it seriously.

### 2.2 What it actually is, and what's underneath [VERIFIED]

An **untagged-PDF → structured-data + Tagged-PDF pipeline**, written in Java,
distributed as a fat JAR with thin Python/Node wrappers.

**The parsing engine is veraPDF, not PDFBox and not MuPDF.** From
`java/opendataloader-pdf-core/pom.xml`:

```xml
<dependency><groupId>org.verapdf</groupId><artifactId>validation-model</artifactId>  <version>${verapdf.version}</version></dependency>
<dependency><groupId>org.verapdf</groupId><artifactId>wcag-validation</artifactId>   <version>${verapdf.version}</version></dependency>
<dependency><groupId>org.verapdf</groupId><artifactId>wcag-algorithms</artifactId>   <version>${verapdf.wcag.algs.version}</version></dependency>
```

with `java/pom.xml` pinning `verapdf.version = 1.31.155` and
`verapdf.wcag.algs.version = 1.31.43`. Remaining runtime deps are only
`jackson-databind 2.22.1`, `commons-cli 1.11.0`, and `okhttp-jvm 5.4.0`
(hybrid-mode HTTP client). That is a strikingly small dependency surface for
what it does.

This matters: the layout-analysis primitives (`TextChunk`, `LineArtChunk`,
`ImageChunk`, `BoundingBox`, `TableBorder`, `ContrastRatioConsumer`,
`TextChunkUtils`) all come from `org.verapdf.wcag.algorithms.*` — the WCAG
accessibility-analysis package maintained by Dual Lab, the veraPDF authors.
OpenDataLoader is, architecturally, **an accessibility-analysis engine
repurposed as a RAG document loader**. That explains its unusual strengths
(reading order, bounding boxes, hidden-text detection, tagging) and its unusual
weaknesses (no bidi, no math, tables only via border/cluster heuristics).

**Class inventory** (`java/opendataloader-pdf-core/src/main/java/org/opendataloader/pdf/`,
~105 classes) [VERIFIED]: `api/` (`OpenDataLoaderPDF`, `Config`, `FilterConfig`,
`AutoTagger`, `OutputWriter`, `TaggingResult`, `cli/CLIOptions`), `processors/`
(28 classes incl. `DocumentProcessor`, `ContentFilterProcessor`,
`HiddenTextProcessor`, `HeaderFooterProcessor`, `HeadingProcessor`,
`ListProcessor`, `TableBorderProcessor`, `ClusterTableProcessor`,
`TableStructureNormalizer`, `TableOfContentsProcessor`, `CaptionProcessor`,
`TextDecorationProcessor`, `AutoTaggingProcessor`, `TaggedDocumentProcessor`,
`HybridDocumentProcessor`), `hybrid/` (18 classes — clients, schema
transformers, page-image caches, `TriageProcessor`, `TextSimilarity`), `json/`
(writer + 18 per-element serializers), `markdown/`, `html/`, `text/`, `pdf/`,
`entities/` (`SemanticFormula`, `SemanticFootnote`, `SemanticPicture`,
`EnrichedImageChunk`), `utils/` (`ContentSanitizer`, `SanitizationRule`,
`BulletedParagraphUtils`, `TextNodeStatistics`, …).

### 2.3 Distribution and runtime model [VERIFIED]

`python/opendataloader-pdf/pyproject.toml`:

```toml
[project]
name = "opendataloader-pdf"
requires-python = ">=3.10"
dependencies = []                    # ← zero Python dependencies

[project.optional-dependencies]
hybrid = ["docling[easyocr]>=2.91.0", "fastapi>=0.136.1",
          "uvicorn>=0.46.0", "python-multipart>=0.0.28"]

[project.scripts]
opendataloader-pdf        = "opendataloader_pdf.wrapper:main"
opendataloader-pdf-hybrid = "opendataloader_pdf.hybrid_server:main"

[tool.hatch.build]
artifacts = ["src/opendataloader_pdf/jar/*.jar", ...]
```

**The base install has zero Python dependencies** and ships a bundled fat JAR.
That is unusually clean for this problem space — contrast `unstructured` at 116
`requires_dist` entries.

**But**: `src/opendataloader_pdf/runner.py` shows the execution model is
subprocess-per-call [VERIFIED, verbatim]:

```python
command = ["java", "-Djava.awt.headless=true", "-Dapple.awt.UIElement=true",
           "-jar", str(jar_path), *args]
```

There is **no in-process API and no long-lived daemon**. The README says so
explicitly, repeated on nearly every code sample: *"Batch all files in one call —
each `convert()` spawns a JVM process, so repeated calls are slow."* For Eulen
this means: **a Java 11+ runtime in the ingestion image**, and an ingestion
design that batches per-corpus rather than calling per-document.

The `[hybrid]` extra is the opposite of lightweight: `docling[easyocr]` transitively
pulls **torch, torchvision, easyocr, rapidocr, pypdfium2, scipy, scikit-image,
opencv-python-headless** (verified against `python/opendataloader-pdf/uv.lock`).
Hybrid mode is a GPU-optional but heavyweight second service.

### 2.4 Output contract [VERIFIED, `schema.json` + `convert_generated.py`]

`schema.json` is a JSON Schema draft-07 document, `$id`
`https://raw.githubusercontent.com/opendataloader-project/opendataloader-pdf/main/schema.json`.

Top level requires `file name`, `number of pages`, `author`, `title`,
`creation date`, `modification date`, `kids`. Every element derives from
`baseElement`:

```json
"baseElement": { "properties": {
    "type": {"type":"string"}, "id": {"type":"integer"},
    "level": {"type":"string"}, "page number": {"type":"integer"},
    "bounding box": {"$ref":"#/$defs/boundingBox"} },
  "required": ["type","page number","bounding box"] }
"boundingBox": { "type":"array", "items":{"type":"number"},
    "minItems":4, "maxItems":4,
    "description":"Bounding box coordinates [left, bottom, right, top]" }
```

`textProperties` adds `font`, `font size`, `text color`, `content`, and a
`hidden text` boolean. `contentElement` is a `oneOf` over `paragraph | heading |
caption | table | textBlock | list | image | headerFooter`. `table` carries
`number of rows`, `number of columns`, `rows`, and — importantly for textbooks —
**`previous table id` / `next table id`, linking a table split across a page
break.** `caption` carries `linked content id`, associating a caption with the
table or figure it describes.

**Every element has a page number and a bounding box in PDF points.** That is
the property Eulen's citation-grounding requirement depends on.

Full `convert()` surface (auto-generated from `options.json` into Python and
TypeScript) [VERIFIED, `python/.../convert_generated.py`]: `output_dir`,
`password`, `format` (`json,text,html,pdf,markdown,tagged-pdf`), `quiet`,
`content_safety_off`, `sanitize`, `keep_line_breaks`, `replace_invalid_chars`,
`use_struct_tree`, `table_method` (`default` border-based | `cluster`),
`reading_order` (`off` | `xycut`), `markdown_page_separator`,
`markdown_with_html`, `text_page_separator`, `html_page_separator`,
`image_output` (`off` | `embedded` base64 | `external`), `image_format`,
`image_dir`, `pages` (`"1,3,5-7"`), `include_header_footer`,
`detect_strikethrough`, `hybrid`, `hybrid_mode`, `hybrid_url`, `hybrid_timeout`,
`hybrid_fallback`, three `hybrid_hancom_ai_*` options, `to_stdout`, `threads`,
`image_resolution` (default **144.0 DPI**), `space_ratio` (default **0.17** —
the gap/font-size ratio above which a space is inserted between glyphs).

`options.json` → generated Python + TypeScript + Java CLI parsers is a nice
single-source-of-truth pattern in its own right.

### 2.5 Academic-layout handling — verified vs. claimed

| Capability | Status | Evidence |
|---|---|---|
| **Multi-column reading order** | **[VERIFIED as implemented]** | `reading_order` option, values `off \| xycut`, default `xycut`. README: *"handles multi-column layouts with XY-Cut++"*. Benchmark reading-order score 0.934 (hybrid) / 0.902 (local) on 200 PDFs "including multi-column and scientific papers". I read the option plumbing and the benchmark claim; I did not read the XY-Cut++ implementation or independently reproduce the benchmark. |
| **Tables — bordered** | **[VERIFIED as implemented]** | `TableBorderProcessor`, `AbstractTableProcessor`, `TableStructureNormalizer`, `--table-method default`. Local-only TEDS-style table score **0.489** — weak. |
| **Tables — borderless/complex** | **[VERIFIED as implemented, hybrid only]** | `ClusterTableProcessor` + `--table-method cluster`; the big number (**0.928**) requires the Docling hybrid backend. README states the improvement as 0.489 → 0.928. |
| **Tables split across pages** | **[VERIFIED]** | `previous table id` / `next table id` in `schema.json`. Genuinely valuable for textbooks. |
| **Headings / hierarchy** | **[VERIFIED]** | `HeadingProcessor`, `LevelProcessor`, `utils/levels/`. Benchmark heading score 0.821 hybrid / 0.739 local — the weakest of the three benchmark axes even in hybrid. |
| **Lists (numbered, bulleted, nested)** | **[VERIFIED]** | `ListProcessor`, `BulletedParagraphUtils` with an explicit `ARABIC_NUMBER_REGEXES` set (`^\d+[ \.\]\)>].*`, `^<\d+>.*`, `^\[\d+\].*`, `^\{\d+\}.*`, `^【\d+】.*`) and `NumberingStyleNames.{ARABIC_NUMBERS, CIRCLED_ARABIC_NUMBERS}`. |
| **Footnotes** | **[VERIFIED as modelled]** | `entities/SemanticFootnote.java` exists. I did not read its detection logic; treat detection quality as unverified. |
| **Captions ↔ figure/table linkage** | **[VERIFIED]** | `CaptionProcessor` + `linked content id`. |
| **Headers / footers / watermarks** | **[VERIFIED]** | `HeaderFooterProcessor`; `--include-header-footer` is opt-*in*, so they are stripped by default. Correct default for RAG chunking. |
| **Table of contents** | **[VERIFIED]** | `TableOfContentsProcessor`, `TOCSerializer`, `TOCItemSerializer`. |
| **Math / formulas → LaTeX** | **[VERIFIED as hybrid-only]** | `entities/SemanticFormula.java`; README requires `--enrich-formula` on the server **and** `--hybrid-mode full` on the client. Sample output: `{"type":"formula","bounding box":[226.2,144.7,377.1,168.7],"content":"\\frac{f(x+h) - f(x)}{h}"}`. **The local Java path does not extract formulas.** |
| **Figure/chart descriptions** | **[VERIFIED as hybrid-only]** | `--enrich-picture-description`, README: *"Uses SmolVLM (256M), a lightweight vision model. Custom prompts supported via `--picture-description-prompt`."* |
| **Native Tagged-PDF structure** | **[VERIFIED]** | `--use-struct-tree`, `TaggedDocumentProcessor`. README warns it *takes precedence over `--hybrid`* and that *"output quality depends on tag quality"*. |
| **OCR for scans** | **[VERIFIED as hybrid-only]** | `--force-ocr`, `--ocr-lang "ko,en"`. README lists supported languages including **`ar`**. The OCR is Docling's (EasyOCR / RapidOCR), not OpenDataLoader's. |

### 2.6 **Arabic and RTL — the critical finding** [VERIFIED]

I grepped `java/`, `python/`, `node/`, `docs/`, `options.json`, and `schema.json`
for `\brtl\b|arabic|bidi|righttoleft|right-to-left|LANG_AR|"ar"`.

**Every hit in the Java core is "Arabic *numerals*"**, i.e. list numbering:
`ArabicNumbersListLabelsDetectionAlgorithm` in
`processors/HeaderFooterProcessor.java:330-332`,
`NumberingStyleNames.ARABIC_NUMBERS` in `processors/ListProcessor.java:72,73,83`,
`ARABIC_NUMBER_REGEXES` in `utils/BulletedParagraphUtils.java:36,127-132`, and
two test references in `LevelProcessorTest.java`. **None of these has anything
to do with Arabic script.**

**There is no bidi handling anywhere in the Java core.** No `Bidi`, no
`direction`, no RTL-aware reading order, no logical-vs-visual ordering.

The only real bidi component in the whole dependency tree is
**`python-bidi 0.6.7`**, and it enters *only* as a transitive dependency of
`easyocr 1.7.2` (verified in `python/opendataloader-pdf/uv.lock:500-540` — the
`easyocr` package block lists `python-bidi` among its dependencies), which is
itself only present under the `[hybrid]` extra. So:

> **Arabic/RTL support in `opendataloader-pdf` exists only in the OCR path, only
> under the `[hybrid]` extra, and only because EasyOCR happens to depend on
> `python-bidi`. The deterministic Java parser — the part that is fast, free of
> torch, and gives you bounding boxes — has none.** [VERIFIED]

**Consequences for Eulen's book library** (scanned Jordanian university
textbooks, presumed largely Arabic):

1. The fast local path (0.015 s/page) is the path with **no RTL handling**. For
   digital Arabic PDFs its reading order and text-chunk merging heuristics
   (`TextProcessor.mergeCloseTextChunks`, `splitTextChunkByWhiteSpaces`,
   `space_ratio = 0.17`) are all written left-to-right and are **unvalidated on
   RTL** — likely to produce reversed or interleaved output. **Unverified in
   either direction; this needs an actual experiment on a real Arabic PDF before
   any adoption decision.** [SPECULATIVE on the failure mode; VERIFIED that no
   RTL code exists.]
2. Because the book library is *scanned*, most pages route to OCR anyway — where
   EasyOCR + `python-bidi` do apply. So the practical Arabic path is
   ODL-as-orchestrator + Docling/EasyOCR-as-engine, which means Eulen is really
   evaluating **Docling's** Arabic quality, not OpenDataLoader's.
3. **Do not rely on ODL alone for Arabic.** Any Arabic ingestion decision must be
   made against a measured sample of real Jordanian textbook scans.

This finding is relevant to — and does **not** resolve — the flagged **[OPEN]**
Arabic-academic-source gap.

### 2.7 Prompt-injection defence — verified implementation, with a caveat

The README claims: *"PDFs can contain hidden prompt injection attacks.
OpenDataLoader automatically filters: hidden text (transparent, zero-size fonts),
off-page content, suspicious invisible layers."* This is one of the two most
Eulen-relevant capabilities in the repo (`CLAUDE.md` §4.8: prompt injection and
jailbreak defence is explicit MVP scope). I read the implementation.

**`api/FilterConfig.java` — the actual defaults** [VERIFIED, verbatim]:

```java
private boolean filterHiddenText   = false;   // ← OFF by default
private boolean filterOutOfPage    = true;
private boolean filterTinyText     = true;
private boolean filterHiddenOCG    = true;
private boolean filterSensitiveData = false;
```

**`filterHiddenText` defaults to `false` at the config-object level.** The
README's "automatically filters … hidden text" is therefore, at minimum,
imprecise about the library default. `--content-safety-off` accepts
`all, hidden-text, off-page, tiny, hidden-ocg`, which implies the CLI enables
them; I did not trace `CLIOptions` far enough to confirm whether the CLI flips
`filterHiddenText` on. **Verify this empirically before depending on it.**

**`processors/HiddenTextProcessor.java`** [VERIFIED]:

```java
private static final double MIN_CONTRAST_RATIO = 1.2d;
...
ContrastRatioConsumer contrastRatioConsumer = new ContrastRatioConsumer();
for (IObject content : contents) {
    if (content instanceof TextChunk) {
        TextChunk textChunk = (TextChunk) content;
        contrastRatioConsumer.calculateContrastRatio(textChunk);
        if (textChunk.getContrastRatio() < MIN_CONTRAST_RATIO) {
            if (!isFilterHiddenText) { textChunk.setHiddenText(true); }
            else { continue; }
        }
    }
    result.add(content);
}
```

Detection is by **WCAG contrast ratio below 1.2**, computed against the actually
rendered page — it needs `StaticContainers.getImagesUtils()`, and logs
`"Hidden-text filtering will be skipped for this document."` and returns
unfiltered when unavailable. Note the two-mode design: when filtering is off it
still **marks** the chunk (`hidden text: true` surfaces in the JSON schema's
`textProperties`), so a downstream consumer can decide. That is the right shape
for Eulen — *flag, then decide at the retrieval boundary*, rather than silently
dropping.

**`processors/ContentFilterProcessor.java`** [VERIFIED] implements the rest:
`filterOutOfPageContents` nulls any object whose bounding box does not overlap
the page box; `processBackgrounds` drops `LineArtChunk`s covering
`>0.5×width && >0.1×height` (or the transpose) of the page;
`TextProcessor.filterTinyText`, `removeSameTextChunks`,
`removeTextDecorationImages`, `trimTextChunksWhiteSpaces`, `compressSpaces`.

**`api/FilterConfig.initializeDefaultRules()` — the `--sanitize` regexes**
[VERIFIED, all ten]: email, `[+]\d+(?:-\d+)+` phone, `[A-Z]{1,2}\d{6,9}`
(passport-like), `\b\d{4}-?\d{4}-?\d{4}-?\d{4}\b` (card), `\b\d{10,18}\b`,
IPv4, IPv6, MAC, `\b\d{15}\b`, and `https?://[A-Za-z0-9.-]+(:\d+)?(/\S*)?`.

**Do not enable `--sanitize` on academic corpora.** `\b\d{10,18}\b` will
obliterate legitimate long numerals; `[A-Z]{1,2}\d{6,9}` matches catalogue,
accession, and chemical identifiers; the URL rule replaces every DOI-resolver and
citation URL with `https://example.com`, destroying exactly the provenance Eulen
needs. It is off by default, which is correct. [VERIFIED regexes; corpus impact
INFERRED.]

**Coverage gap [VERIFIED by absence]:** these filters address *visually hidden*
injection. They do **not** address injection embedded as ordinary visible text
("Ignore previous instructions…" printed in a figure caption, or written into a
scanned page and recovered by OCR). Nothing in the repo does semantic injection
screening. Eulen still needs its own defence at the point retrieved passages
enter the prompt. OpenDataLoader reduces the attack surface; it does not close it.

**Other security-relevant surface [VERIFIED]:** `--password` for encrypted PDFs;
`exceptions/EncryptedTaggedPdfNotSupportedException`, `InvalidPdfFileException`,
`TempDirectoryNotWritableException` — real typed failure modes, useful for an
ingestion state machine. `--image-resolution` (default 144.0 DPI) directly caps
rasterisation memory, which is the practical lever against decompression/render
bombs. I found **no** explicit page-count, file-size, or wall-clock limit in the
core; those must be imposed by the caller.

### 2.8 The triage architecture — the most transferable idea in this group

`hybrid/TriageProcessor.java` decides, **per page**, whether to use the cheap
deterministic Java path or the expensive AI backend. Class doc, verbatim
[VERIFIED]:

> The triage uses a **conservative strategy** that minimizes false negatives
> (missed tables). It's acceptable to send simple pages to the backend (false
> positives) since the backend can process them correctly, just slower.

Signal ladder, from `docs/hybrid/experiments/triage/triage-experiments.md`
[VERIFIED]:

| Priority | Signal | Confidence |
|---|---|---|
| 0 | `replacementCharRatio >= 0.3` (broken CID fonts) | 1.0 |
| 1 | `hasTableBorder` | 1.0 |
| 2 | `hasVectorTableSignal` (grid lines, border lines, line art) | 0.95 |
| 3 | `hasTextTablePattern` | 0.9 |
| 4 | `hasSuspiciousPattern` — **disabled 2026-01-03** | 0.85 |
| 5 | `lineToTextRatio > 0.3` | 0.8 |
| 6 | `alignedLineGroups >= 5` | 0.7 |

Named constants, all `[VERIFIED]` in `TriageProcessor.java`:
`DEFAULT_LINE_RATIO_THRESHOLD = 0.3`, `DEFAULT_ALIGNED_LINE_GROUPS_THRESHOLD = 5`
(raised from 3 by Experiment 002), `DEFAULT_GRID_GAP_MULTIPLIER = 3.0`,
`MIN_LINE_COUNT_FOR_TABLE = 8`, `MIN_GRID_LINES = 3`,
`MIN_ROW_SEPARATOR_PATTERN = 5`, `MIN_LINE_ART_FOR_TABLE = 8`,
`LINE_LENGTH_TOLERANCE = 0.05`, `MIN_ALIGNED_SHORT_LINES = 2`,
`MIN_CONSECUTIVE_PATTERNS = 2`, `MIN_LARGE_IMAGE_RATIO = 0.11`,
`MIN_IMAGE_ASPECT_RATIO = 1.75`, `HIGH_PATTERN_COUNT_THRESHOLD = 30`,
`MIN_TABLE_PATTERNS = 3`, `MIN_PATTERN_DENSITY = 0.10`,
`MULTI_COLUMN_X_SHIFT_RATIO = 2.0`, `BASELINE_EPSILON = 0.1`,
`X_DIFFERENCE_EPSILON = 1.5`.

**And — unusually honest — the experiment log publishes how badly it performs**
[VERIFIED, `triage-experiments.md`, over 200 documents of which 42 contain tables]:

| State | Precision | Recall | F1 | FP | FN |
|---|---|---|---|---|---|
| Baseline (Exp 001) | 27.15% | 97.62% | 42.49% | 110 | 1 |
| After Exp 002 | 37.96% | 97.62% | 54.67% | 67 | 1 |
| After Exp 003 (`hasSuspiciousPattern` disabled) | ~42% | 95.24% | 58.39% | 55 | 2 |
| "Only reliable signals" (evaluated, not adopted) | 56.25% | 85.71% | 67.92% | 28 | 6 |

**Read this as a cost model, not a defect.** Precision ~42% at recall ~95% means
**roughly 55–58% of pages routed to the expensive backend did not need to be.**
The project accepts that deliberately, because a missed table costs more than a
wasted backend call. Eulen must price the same trade explicitly: for a scanned
Arabic textbook corpus the "expensive path" is OCR on nearly every page anyway,
which inverts the economics entirely.

**The CID-font quality gate is the single best idea here.**
`docs/superpowers/specs/2026-03-16-cid-font-detection-design.md` [VERIFIED, read
in full] documents it precisely, and `ContentFilterProcessor.java` implements it
[VERIFIED, verbatim]:

```java
double replacementCharRatio = TextProcessor.measureReplacementCharRatio(pageContents);
StaticLayoutContainers.setReplacementCharRatio(pageNumber, replacementCharRatio);
if (replacementCharRatio >= 0.3) {
    LOGGER.log(Level.WARNING,
        "Page {0}: {1,number,#.#%} of characters are replacement characters (U+FFFD). "
        + "This PDF likely contains CID-keyed fonts without ToUnicode mappings. "
        + "Text extraction may be incomplete. Consider enabling hybrid OCR fallback with --hybrid docling-fast.",
        new Object[]{pageNumber + 1, replacementCharRatio});
}
TextProcessor.replaceUndefinedCharacters(pageContents, config.getReplaceInvalidChars());
```

Design-doc rationale, verbatim: *"**Threshold**: 30%. CID-affected pages
typically show 90%+ replacement characters. 30% catches real problems while
avoiding false positives from PDFs with occasional unmappable glyphs."* Plus the
correctness argument for the measurement point (U+FFFD is not whitespace, so it
survives the preceding merge/trim/split passes untouched) and an explicit note
that `clearContainers()` **must** clear the per-page map to prevent
cross-document leakage in batch runs.

**This is a per-page extraction-confidence score that costs nothing to compute
and routes automatically.** Eulen's book-library pipeline needs exactly this
shape of gate — and needs more axes than one (§4.2).

### 2.9 Performance and benchmarks [VERIFIED as reported claims]

README benchmark table (200 real-world PDFs, from the sibling repo
`opendataloader-project/opendataloader-bench`):

| Engine | Overall | Reading order | Table | Heading | s/page | License |
|---|---|---|---|---|---|---|
| **opendataloader [hybrid]** | **0.907** | **0.934** | **0.928** | 0.821 | 0.463 | Apache-2.0 |
| nutrient | 0.885 | 0.925 | 0.708 | 0.819 | **0.008** | Commercial |
| docling | 0.882 | 0.898 | 0.887 | **0.824** | 0.762 | MIT |
| marker | 0.861 | 0.890 | 0.808 | 0.796 | 53.932 | (listed GPL-3.0 — **outdated**, see §3.1) |
| unstructured [hi_res] | 0.841 | 0.904 | 0.588 | 0.749 | 3.008 | Apache-2.0 |
| edgeparse | 0.837 | 0.894 | 0.717 | 0.706 | 0.036 | Apache-2.0 |
| **opendataloader [local]** | 0.831 | 0.902 | **0.489** | 0.739 | **0.015** | Apache-2.0 |
| mineru | 0.831 | 0.857 | 0.873 | 0.743 | 5.962 | AGPL-3.0 |
| pymupdf4llm | 0.732 | 0.885 | 0.401 | 0.412 | 0.091 | AGPL-3.0 |
| markitdown | 0.589 | 0.844 | 0.273 | 0.000 | 0.114 | MIT |

**These are the vendor's own numbers on the vendor's own benchmark.** Take the
*ordering* as a hypothesis, not a fact. Two things do survive the scepticism:
(a) the local-vs-hybrid delta is published honestly — ODL local is **0.831 with a
0.489 table score**, worse than docling overall; (b) the ~31× speed gap between
local (0.015 s/page) and hybrid (0.463 s/page) is what makes triage worth
building at all.

`docs/hybrid/experiments/speed/speed-experiment-2026-01-03.md` [VERIFIED],
200 documents:

| Approach | Avg s/doc | Speedup |
|---|---|---|
| `docling-serve` HTTP baseline | 2.283 | — |
| **FastAPI + Docling SDK singleton** | **0.685** | **3.3×** |
| Persistent Python subprocess | 0.661 | 3.5× |

The finding — *keep the model/SDK resident in one process instead of paying
startup per request* — is exactly the pattern Eulen's own FastAPI backend should
use for any ingestion worker. Note the irony: they proved this for Docling, then
shipped a Python wrapper that **spawns a fresh JVM per `convert()` call** (§2.3).

### 2.10 Ecosystem [VERIFIED]

- **LangChain loader**: `pip install langchain-opendataloader-pdf` →
  `from langchain_opendataloader_pdf import OpenDataLoaderPDFLoader`.
  Useful as a reference implementation of the chunking contract; Eulen has no
  stated LangChain commitment and should not acquire one for this.
- **MCP server**: `python/opendataloader-pdf-mcp/` with
  `src/opendataloader_pdf_mcp/server.py`. Note `CLAUDE.md` §4.6 —
  *"Connectors and MCP are future scope, not MVP."* Reference only.
- **Node SDK**: `node/opendataloader-pdf` — same JAR-subprocess model
  (`scripts/setup.cjs`, `src/index.ts`, `executeJar.unit.test.ts`).
- **PDF Association / Dual Lab (veraPDF authors) collaboration**, Well-Tagged PDF
  spec, veraPDF-validated auto-tagging. Real credibility for the tagging path.

### 2.11 Applicability to Eulen, by subsystem

| Subsystem | Relevance | Assessment |
|---|---|---|
| **Retrieval-ingestion — book library** (`CLAUDE.md` §4.2: scan → OCR → clean → chunk/filter → index) | **Very high, with a hard Arabic caveat** | ODL implements four of the five stages Eulen has specified: header/footer/watermark stripping (opt-in inclusion, so stripped by default), heading hierarchy, list and table structure, ToC detection, and Markdown/JSON output shaped for chunking. Precisely the *"discard front matter/indices/boilerplate, retain academic content"* step. **But the corpus is Arabic and ODL's deterministic path has no RTL handling (§2.6).** |
| **Retrieval — citation grounding** (`EULEN_UX_BLUEPRINT.md` §12.7: every grounded claim traceable to a specific location in the source) | **Very high** | Bounding box + page number on *every* element, plus stable `id`, plus `caption.linked content id`, plus `previous/next table id`. This is the exact metadata a chunk needs to carry so a citation can point at a rectangle on a page. §4.1 shows the end-to-end path. |
| **Document processing — attachments** (`CLAUDE.md` §4.5: extractable **and** safe, converted to model-consumable extracted content, never raw bytes) | **Very high** | Both halves of the capability-and-risk test in one tool: extraction quality signals (`replacementCharRatio`, `hidden text` flags, typed exceptions) and risk filters (hidden text, off-page, tiny, hidden OCG, `--image-resolution` memory cap). Informs but does **not** resolve the **[OPEN]** attachment-type allowlist. |
| **Security — prompt injection** (`CLAUDE.md` §4.8, MVP scope) | **High but partial** | Removes the *visually hidden* injection class at ingestion (§2.7). Does nothing about injection in visible text. Note the `filterHiddenText = false` default. |
| **Academic sources — arXiv / PMC OA / DOAJ PDFs** | **High** | Multi-column + reading order + reference extraction is the core need. See §3.1 on Grobid, which beats it specifically on references/bibliography. |
| **Library — user-uploaded scanned pages and PDFs** (§4.2) | **High** | Same pipeline; per-user rather than per-corpus. Cost model differs sharply (§4.3). |
| **Infrastructure** | **Medium, with friction** | Requires **Java 11+** in a Python/FastAPI stack, plus a second heavyweight service (torch) for hybrid. A real operational tax. |
| **Writer — PDF export** | **Low** | ODL parses PDFs; it does not author them. The one exception: `--format tagged-pdf` produces accessible Tagged PDFs, which is a differentiating *export* capability neither pdfcn nor `@react-pdf/renderer` offers. |
| Model / Agent performance, Web Search, Deep Research, Council, chat harness, memory | **None / indirect** | Only via retrieval quality. |

### 2.12 Non-obvious and transferable ideas

1. **Extraction-confidence as a first-class, per-page, routable signal**
   (§2.8). Not "did it work" but "how well, measurably, and what do we do about
   it". Generalise beyond `replacementCharRatio`.
2. **Flag rather than delete.** `hidden text: true` in the JSON output when
   filtering is off (§2.7) — push the drop/keep decision to the consumer that
   has the context.
3. **Confidence-scored triage with an asymmetric cost model** (§2.8) — and
   *publishing your own precision/recall so the cost is visible*.
4. **`options.json` as single source of truth**, code-generating the Python
   `convert()`, the TypeScript `convert()`, and the Java CLI parser. Kills
   three-way drift.
5. **Element-level linkage in the output schema** (`caption.linked content id`,
   `previous/next table id`). A chunk that knows its caption and its
   continuation is a materially better retrieval unit.
6. **Structure-tree-first with an explicit precedence rule.** `--use-struct-tree`
   *beats* `--hybrid` and logs a warning when both are set — plus a documented
   caveat that badly-tagged PDFs are worse than heuristics.
7. **Typed, actionable failure modes** (`EncryptedTaggedPdfNotSupportedException`,
   `InvalidPdfFileException`, `TempDirectoryNotWritableException`) instead of a
   generic parse error.

### 2.13 Blind spots

- **No RTL / no bidi in the deterministic path** (§2.6). The dominant risk.
- **Local table quality is poor** — 0.489. The headline 0.928 is Docling's.
- **No formulas, no OCR, no figure descriptions in the local path.**
- **JVM-per-call Python wrapper** (§2.3) with no daemon mode — while their own
  speed experiment proves the resident-process pattern is 3.3× faster.
- **`--threads > 1` is marked experimental** and documented as producing output
  that *"may vary slightly on some PDFs"* — non-determinism in a pipeline that
  otherwise sells determinism. Ignored in hybrid mode entirely.
- **No Word/Excel/PPT** — explicitly "No" in the capability matrix. Eulen's
  attachment policy will need a second tool for Office formats.
- **Open-core pull.** PDF/UA export and Accessibility Studio are already
  enterprise; "Hancom Data Loader" is the Q2–Q3 2026 roadmap item. Depend on the
  Apache-2.0 core; do not architect around the roadmap.
- **Benchmark is self-published.** Treat as a hypothesis (§2.9).
- **Star/watcher ratio anomaly** (§2.1).

### 2.14 Concrete opportunities — disposition, effort, impact

| # | Opportunity | Disposition | Effort | Impact | Cost-efficiency |
|---|---|---|---|---|---|
| 2.14.1 | **Run the Arabic experiment before anything else**: 20–30 real Jordanian textbook pages (scanned) + 10 digital Arabic PDFs through ODL local, ODL hybrid+OCR(`ar`), and Docling direct. Score reading order, text fidelity, table structure. | **Test experimentally — gating decision** | ~3–4 days incl. building the scoring harness | **Very high** — this single result decides whether ODL is in Eulen's ingestion path at all | **Very high** |
| 2.14.2 | Adopt the **element-level bbox + page + id + linkage** output contract for Eulen's own chunk schema, whatever parser wins | **Adapt as idea** (or reuse `schema.json` directly as a starting point — Apache-2.0) | ~1–2 days of schema design | **Very high** — it is the substrate of the §12.7 citation-grounding guarantee | **Very high** |
| 2.14.3 | Build a **multi-axis per-page extraction-confidence gate** generalising `replacementCharRatio >= 0.3` (add: chars/page floor, glyph-coverage against the page's declared script, image-area ratio, tagged-vs-untagged) driving OCR/VLM routing | **Adapt as idea** — the concept, not the Java | ~1 week | **Very high** — this is the quality/cost dial for the entire book library | **Very high** |
| 2.14.4 | Adopt the **flag-don't-delete** convention for hidden/suspicious text, deciding at the retrieval boundary rather than at parse time | **Adapt as idea** | ~1 day | High — recoverable, auditable, and the right seam for injection defence | **Very high** |
| 2.14.5 | Use ODL (local path) as the ingestion parser for **English/Latin-script** academic PDFs (arXiv, PMC OA, DOAJ) | **Integrate directly**, contingent on 2.14.1 not revealing a blocker and on accepting a JVM in the ingestion image | ~1 week (JVM in image, batch orchestration, JSON→chunk mapping) | High | **High** |
| 2.14.6 | Use `--format tagged-pdf` on Writer/Council PDF exports to ship accessible documents | **Retain as reference / revisit post-MVP** | ~2–3 days | Low-medium at MVP; a differentiator later | Medium |
| 2.14.7 | Adopt the **`options.json` → generated multi-language client** pattern for Eulen's own ingestion-worker config | **Adapt as idea** | ~2 days | Medium | High |
| 2.14.8 | Adopt the **resident-process worker** finding (3.3× over per-request startup) for Eulen's FastAPI ingestion workers | **Adapt as idea** | Design-time | Medium-high | Very high |
| 2.14.9 | ODL's **hybrid mode as shipped** (Docling + torch + EasyOCR sidecar) | **Test experimentally, then decide** — likely better to call Docling directly and skip the Java orchestration layer for the OCR-heavy Arabic corpus | ~1 week spike | Medium | Medium — the triage layer's value collapses when nearly every page needs OCR anyway |
| 2.14.10 | LangChain loader, MCP server | **Retain as reference only** — MCP is explicitly out of MVP scope | — | — | — |

---

## 3. Complementary package landscape

### 3.1 Python backend — PDF parsing / structure recovery

All facts below verified against the live PyPI JSON API on 2026-08-20 unless
marked otherwise.

| Package | Version | License | Deps | What it is | Fit for Eulen |
|---|---|---|---|---|---|
| **`pypdf`** | 6.16.1 | BSD-3 | small; extras `crypto`, `cryptodome`, `fonts`, `image`, **`rtl-text`**, `full` | Pure-Python PDF object model: split, merge, rotate, encrypt/decrypt, metadata, extract text. **Ships an explicit `rtl-text` extra pulling `arabic-reshaper`** [VERIFIED in `requires_dist`: `arabic-reshaper; extra == "rtl-text"` and `; extra == "full"`] | **Adopt for manipulation, not extraction.** Page-range splitting for the scan pipeline, decryption probing, page-count/metadata pre-flight, stripping `/OpenAction` and embedded files from untrusted uploads. Its own text extraction is weak — do not use it for retrieval text. |
| **`pdfplumber`** | 0.11.10 | MIT | exactly 3: `pdfminer.six==20260107`, `Pillow>=12.2.0`, `pypdfium2>=5.9.0` | Character-level introspection: every char with `x0/x1/top/bottom/fontname/size`, plus `extract_words`, `extract_tables`, and per-page debug images | **Adopt as the diagnostic and ground-truth tool.** Its char-level access is the cleanest way to *measure* whether an Arabic page came out in logical order — exactly the harness 2.14.1 needs. MIT with 3 deps is the best licence/weight ratio in the table. Too slow for bulk. |
| **`PyMuPDF` / `pymupdf4llm`** | 1.28.2 | **AGPL-3.0 or Artifex commercial** [VERIFIED — PyPI `license` field reads *"Dual Licensed - GNU AFFERO GPL 3.0 or Artifex Commercial Lic…"*] | zero (bundles MuPDF) | The fastest general PDF library in Python by a wide margin — extraction, rendering, redaction, annotation, page ops. `pymupdf4llm` adds Markdown/chunk output | **Licence blocker.** AGPL-3.0 for a hosted service is a real exposure; the alternative is an Artifex commercial licence with a real price tag. **Do not adopt without a founder decision.** Note ODL's own benchmark scores `pymupdf4llm` at 0.732 overall with a 0.401 table score — you would be taking on the licence risk for the *weakest* structure quality in the table. |
| **`docling`** | 2.120.3 | **MIT** [VERIFIED — `LICENSE` at `docling-project/docling` reads *"MIT License / Copyright (c) 2024 International Business Machines"*] | now a meta-package over `docling-slim[…]` extras: `standard`, `feat-ocr-easyocr`, `feat-ocr-rapidocr-onnx`, `feat-ocr-tesserocr`, `feat-ocr-mac`, `models-onnxruntime`, `models-vlm-inline`, `models-remote` | IBM's layout + table-structure models (DocLayNet, TableFormer) + OCR + a unified `DoclingDocument`; multi-format (PDF, DOCX, HTML, XLSX, PPTX) | **The strongest single candidate for Eulen's Python ingestion core.** MIT; 0.882 overall / 0.887 table on ODL's *own* benchmark (i.e. ODL rates it above ODL-local); it is literally the engine behind ODL's hybrid mode; the granular `docling-slim` extras let you install only the OCR backend you need; and it handles DOCX/PPTX/XLSX, which ODL explicitly does not. **Calling Docling directly removes the Java layer entirely.** Cost: model weights + torch/onnxruntime, and 0.762 s/page. |
| **`marker-pdf`** | 2.0.0 | **Code Apache-2.0; model weights modified OpenRAIL-M** [VERIFIED — `LICENSE` is Apache-2.0; README: *"Our model weights use a modified AI Pubs Open Rail-M license (free for research, personal use, and startups under $5M funding/revenue)"*] | 26 incl. `surya-ocr`, `pdftext`, and **`anthropic`, `openai`, `google-genai` clients** | GPU-first PDF→Markdown/JSON with LLM-assisted refinement | **Note the licence carefully — ODL's benchmark table listing it as "GPL-3.0" is outdated.** Free for Eulen today; a revenue cliff at $5M. 53.9 s/page in ODL's benchmark makes bulk ingestion of a textbook corpus economically implausible without GPUs. Its dependency `surya-ocr` (Apache-2.0, "OCR, layout, reading order, and table recognition in 90+ languages") is worth evaluating **standalone** for Arabic. |
| **`surya-ocr`** | 0.22.1 | Apache-2.0 | 18, incl. `torch>=2.7`, `transformers>=5.12` | OCR + layout + reading order + table recognition, 90+ languages, from Datalab | **Test experimentally, high priority for Arabic.** It is the only tool in this table whose headline claim is *reading order* alongside OCR across 90+ languages — the exact combination Arabic scanned textbooks need. Verify Arabic coverage and RTL reading-order behaviour empirically. |
| **`unstructured`** | 0.25.2 | Apache-2.0 | **116** `requires_dist` entries | Broad multi-format document → elements | **Avoid as a core.** 0.841 (hi_res) at 3.008 s/page, 0.588 table, and 116 dependencies. Poor value against Docling. Reference for its element taxonomy only. |
| **`camelot-py`** | 2.0.0 | MIT | 39, now incl. `torch`, `transformers`, `timm`, `rapidocr-onnxruntime`, `ghostscript` | Dedicated table extraction, `lattice` + `stream` flavours, now with a transformer backend | **Retain as a targeted fallback.** Worth a look only if a measured table-quality gap survives the primary parser. Note it has grown a torch dependency — no longer the light tool it was. |
| **`tabula-py`** | 2.10.0 | MIT | 12, incl. `jpype1` | Wrapper over `tabula-java` | Skip. Another JVM dependency for strictly less than Docling/Camelot give. |
| **`llama-parse`** | 0.6.94 | proprietary service | 1 (`llama-cloud-services`) | **Hosted** parsing API | **Reject on architecture, not quality.** Sending scanned copyrighted textbooks to a third-party cloud parser adds a new data-egress surface on top of the already-**[OPEN]** copyright exposure. Per-page pricing also scales linearly with a corpus Eulen intends to grow. Do not evaluate further without a founder decision. |
| **`Grobid`** | (Java service) | **Apache-2.0** [VERIFIED, `kermitt2/grobid` `Readme.md` on `master`] | Docker image | ML structure extraction for *scholarly* PDFs → TEI/XML. README-reported accuracy: reference extraction *"around .87 F1-score against an independent PubMed Central set of 1943 PDF containing 90,125 references, and around .90 on a similar bioRxiv set"*; citation-context resolution *".76 to .91 F1"*; **"PDF coordinates for extracted information, allowing to create 'augmented' interactive PDF based on bounding boxes"** | **The best tool in this list for one specific job Eulen has:** turning an academic PDF's bibliography into structured references. That maps directly onto `EULEN_UX_BLUEPRINT.md` §13.1's **BibTeX/RIS export** and Library's reference-manager sync (§4.2). It also emits bounding boxes, so it composes with the citation-grounding path (§4.1). Cost: a second JVM service. Scholarly-article-shaped input only — **not** for textbooks. |
| **`rapidocr-onnxruntime`** | 1.4.4 | Apache-2.0 | 9, ONNX Runtime (no torch) | CPU-friendly ONNX OCR | **Worth an Arabic evaluation as the low-cost OCR tier.** Avoiding torch in the ingestion image is a meaningful infrastructure saving if quality holds. |

**Python-side synthesis.** The strongest configuration on current evidence is
**Docling (MIT) as the primary structural parser**, `pdfplumber` (MIT) as the
measurement/diagnostic harness, `pypdf` for object-level manipulation and upload
hardening, **Grobid for the academic-reference lane specifically**, and an
empirically-chosen OCR tier (Surya vs. EasyOCR vs. RapidOCR) decided by an Arabic
bake-off. `opendataloader-pdf` earns its place if — and only if — its
bounding-box output contract, its filters, and its triage discipline prove worth
a JVM in the image; several of its best ideas are reusable without adopting it.
**`PyMuPDF` is excluded on licence until a founder decides otherwise.**

### 3.2 TypeScript / frontend — under the shadcn/ui exclusivity constraint

First, the constraint as stated: *"shadcn/ui is the exclusive component library —
no native or raw HTML elements. Every UI element is a customized shadcn/ui
component."* The correct reading is **architectural**, not literal: shadcn/ui is
itself a set of Radix-primitive-based components you copy into your repo and own.
A library that (a) ships **headless** primitives with no opinion on markup or
styling, (b) is built on Radix conventions, and (c) is composed *inside*
shadcn/ui chrome is compatible in spirit and in practice. A library that ships
its own opinionated, pre-styled UI is not.

That distinction decides everything below.

#### 3.2.1 `@anaralabs/lector` — the highest-value find in this group

[VERIFIED — npm metadata, plus the repo cloned and read.]

| Field | Value |
|---|---|
| Package | `@anaralabs/lector` **3.14.8** |
| License | **MIT © [Anara](https://anara.com)** |
| npm created / modified | 2025-03-20 / 2026-08-11 |
| Description | "A headless PDF viewer for React" |
| Dependencies | `@floating-ui/react`, **`@radix-ui/react-slot`**, `@tanstack/react-virtual`, `react-dom`, `use-debounce`, `uuid`, `zustand` |
| Peer deps | `pdfjs-dist ^5.5.207`, `react >=19` |
| Bundle budget | `size-limit` 150 kB for `dist/index.js` |

**Anara is one of the competitors Eulen already researched** —
`docs/evaluations/competitors/ANARA_RESEARCH.md` exists in this very repository. Anara has open-sourced,
under MIT, the PDF-reading layer of the product Eulen is benchmarking against.

**Full public API** [VERIFIED, `packages/lector/src/index.ts`, read in full]:

```
Components: Root, Pages, Page, CanvasLayer, TextLayer, HighlightLayer,
            AnnotationLayer, AnnotationHighlightLayer, ColoredHighlightLayer,
            CustomLayer, Outline, OutlineItem, OutlineChildItems,
            Search, SelectionTooltip, AnnotationTooltip,
            Thumbnails, Thumbnail, CurrentZoom, ZoomIn, ZoomOut,
            CurrentPage, NextPage, PreviousPage, TotalPages
Hooks:      usePdf, usePdfJump, useSearch, useAnnotations, usePageRendered,
            usePdfPageNumber, useSelectionDimensions, usePDFLinkService,
            useCreatePDFLinkService
Utilities:  calculateHighlightRects, LinkService,
            createDarkModeColorMap, DEFAULT_DARK_MODE_COLORS
Types:      Annotation, HighlightRect, ColoredHighlight, SearchResult,
            SearchResults, ColorScheme, DarkModeColors, RenderColorMap
```

Why this is the right architectural fit:

- **Genuinely headless.** `HighlightLayer` accepts `asChild?: boolean` and uses
  `Slot` from `@radix-ui/react-slot` [VERIFIED,
  `src/components/layers/highlight-layer.tsx:1,13`] — the same composition
  contract every shadcn/ui component uses. `src/components/primitive.tsx` is a
  plain `forwardRef` factory over a fixed tag list; you supply all styling.
- **The citation-grounding geometry is a public type** [VERIFIED,
  `src/internal.ts:23`]:
  ```ts
  export type HighlightRect = {
    pageNumber: number; top: number; left: number; height: number; width: number;
    type?: "pixels" | "percent";
    style?: (rect: HighlightRect) => React.CSSProperties;
  };
  ```
  `HighlightLayer` renders them as percentages
  (`top: `${rect.top}%``, …), so highlights are resolution- and zoom-independent.
- **Programmatic navigation to a rect** [VERIFIED,
  `src/hooks/pages/usePdfJump.tsx`]:
  `jumpToPage(pageIndex, {align, behavior})`, `jumpToOffset(offset)`, and
  `scrollToHighlightRects(rects: HighlightRect[], type: "pixels"|"percent", align?, additionalOffset?, behavior?): boolean`.
- **Annotation model already exists** [VERIFIED, `src/hooks/useAnnotations.ts`]:
  ```ts
  export interface Annotation {
    id: string; pageNumber: number;
    highlights: HighlightRect[]; underlines?: HighlightRect[];
    color: string; borderColor: string; comment?: string;
    createdAt: Date; updatedAt: Date;
    metadata?: Record<string, unknown>;   // ← a place to hang a chunk id
    isCommentPending?: boolean;
  }
  ```
  backed by a zustand store with `add/update/delete/setAnnotations`.
- **Virtualised rendering** via `@tanstack/react-virtual` — necessary for
  400-page scanned textbooks.
- **`useSelectionDimensions`** — the primitive behind Library's *"save this
  passage"* flow (`EULEN_UX_BLUEPRINT.md` §4.2 "Saved sources").
- **Theme-aware rendering, not a CSS filter** [VERIFIED, `src/lib/dark-mode.ts`]:
  `RenderColorMap = (color: string) => string`, with a Lab-space mapping and
  `DEFAULT_DARK_MODE_COLORS = { background: "#141210", foreground: "#eae6e0" }`
  — *"Darker warm gray (red ≥ green ≥ blue): easier on the eyes than a cool or
  pure-black surface, and white paper maps onto it exactly."* Real dark-mode PDF
  reading, which matters for a study product.
- **Arabic/RTL** — lector's own source contains **no** RTL/bidi code
  [VERIFIED by grep], but it does not need any: `CanvasLayer` renders through
  pdf.js (which draws the PDF's own embedded, already-shaped glyphs), and
  `TextLayer` positions pdf.js's `getTextContent()` output. **pdf.js implements
  the Unicode Bidirectional Algorithm itself** — `mozilla/pdf.js`
  `src/core/bidi.js`, header verbatim: *"Implements a subset of the Unicode
  Bidirectional Algorithm (UBA). Specification: https://www.unicode.org/reports/tr9/tr9-48.html"*
  [VERIFIED]. So Arabic text selection and search in lector inherit pdf.js's
  bidi handling for free. **This is the only project examined in this group with
  a credible Arabic story, and it earns it by delegation.**

**Risks:** `version: "0.0.0-semantically-released"` in `package.json` (versions
come from CI); `react >= 19` peer requirement; a small maintainer base (authored
by `andrewdoro`); and it inherits every pdf.js CVE, so `pdfjs-dist` must be kept
current and rendering must run with `isEvalSupported: false` and no
auto-`/OpenAction` execution when displaying untrusted uploads.

#### 3.2.2 The rest of the frontend field

| Package | Version / licence | Assessment against the shadcn constraint |
|---|---|---|
| **`pdfjs-dist`** (Mozilla) | 6.2.108, **Apache-2.0**, zero deps [VERIFIED] | The foundation everything else sits on. Using it *directly* means hand-writing virtualisation, text-layer positioning, search, and highlight geometry — weeks of work lector already did under MIT. **Adopt as the engine, via lector, not bare.** |
| **`react-pdf`** (wojtekmaj) | 10.4.1, MIT, deps `pdfjs-dist` + 7 small utils [VERIFIED] | Mature (npm-created 2014) and widely used, but component-shaped rather than headless: `<Document>`/`<Page>` own their DOM and ship CSS. Highlighting and annotation must be bolted on. **Weaker fit than lector under the exclusivity constraint. Retain as fallback.** |
| **`@embedpdf/core`** | 2.15.0, **MIT**, npm-created 2025-06-12, modified 2026-08-16, peers React/Vue/Svelte/Preact [VERIFIED via npm]. Docs state a **PDFium-WASM** engine (not pdf.js), viewport virtualisation, 16+ plugins — Zoom, Selection, **Annotation**, Thumbnail, Search, Rotate, Pan, Print, Export, Capture, **Redaction**, **i18n** — and explicitly lists shadcn/ui among compatible libraries [VERIFIED via WebFetch of `embedpdf.com/react-pdf-viewer`] | **The strongest alternative to lector, and a genuinely different bet.** PDFium is Chrome's renderer — typically better fidelity than pdf.js on gnarly PDFs — and `Redaction` + `Export` are capabilities lector lacks. Against it: a bigger WASM payload, a framework-agnostic plugin architecture that is less naturally React/Radix-shaped, and **no verified bidi story** (PDFium does shape correctly; the *text layer* behaviour for Arabic is unverified). **Test experimentally head-to-head with lector, on real Arabic scans.** |
| **`@react-pdf/renderer`** | 4.6.1, MIT, npm-created 2018-08-04, modified 2026-08-14 [VERIFIED] | The mature incumbent in the niche pdfcn targets — 8 years old vs. pdfcn's 9 days and takumi-pdf's 3 weeks. If Eulen wants React-authored PDF export today, **this is the lower-risk choice than pdfcn**, at the cost of pdfcn's registry ergonomics and dual-base abstraction. Its own Arabic/RTL support requires explicit font registration and is a known rough edge — verify before committing. |
| **`pdf-lib`** + `@pdf-lib/fontkit` | 1.17.1 / 1.1.1, MIT, **last published 2022-05-12** [VERIFIED] | Low-level PDF assembly and modification in pure JS. Unmaintained for four years. **Reference only.** |
| **PDFx** (Akash Pise) | site only; built on `@react-pdf/renderer` [VERIFIED via WebFetch] | Same niche and near-identical component set to pdfcn (§1.8). No verifiable repo or npm package found. **Do not adopt; useful only as provenance evidence.** |
| **`shadcn-labs/editorcn`** (38★), **`slidecn`** (3★) [VERIFIED via GitHub API] | Nominally map to Writer's document and slide sub-editors | **Reference only** at these adoption levels. Eulen's rich-text canvas is a much larger decision (ProseMirror/Tiptap/Lexical class) that this group's scope does not cover. |

---

## 4. Cross-cutting synthesis

Ranked by practical value × impact ÷ effort.

### 4.1 — `opendataloader-pdf`'s bounding boxes + `@anaralabs/lector`'s highlight rects compose into Eulen's citation-grounding guarantee, end to end [VERIFIED on both sides; the composition is INFERRED and untested]

This is the finding that justifies the whole group. Neither repo advertises it,
and it emerged only because both were read at the source level.

`opendataloader-pdf` emits, for every element [VERIFIED, `schema.json`]:

```json
{ "type": "paragraph", "id": 42, "page number": 7,
  "bounding box": [72.0, 400.0, 540.0, 650.0], "content": "…" }
```
— `[left, bottom, right, top]` in PDF points, origin bottom-left.

`@anaralabs/lector` consumes [VERIFIED, `src/internal.ts:23`,
`src/hooks/pages/usePdfJump.tsx`]:

```ts
scrollToHighlightRects(rects: HighlightRect[], type: "pixels" | "percent", …): boolean
// HighlightRect = { pageNumber, top, left, height, width, type?, style? }
```
— origin top-left, and `HighlightLayer` renders in **percent**, so a
resolution-independent conversion exists:

```
left%   = left_pt / pageWidth_pt  * 100
top%    = (pageHeight_pt - top_pt) / pageHeight_pt * 100
width%  = (right_pt - left_pt)  / pageWidth_pt  * 100
height% = (top_pt   - bottom_pt) / pageHeight_pt * 100
```

Store the bbox and page number **on the chunk** at ingestion; at answer time the
citation carries them; clicking it calls `scrollToHighlightRects` and the student
sees the exact passage highlighted on the original page. That is
`EULEN_UX_BLUEPRINT.md` §12.7 — *"the actual passage, traceable back to a
specific location in the source document"* — satisfied literally rather than
approximately, and it is what distinguishes a trustworthy academic assistant from
a plausible one.

**Disposition:** adapt the contract at both ends; prototype the coordinate
transform early, because it constrains the chunk schema and is expensive to
retrofit. **Effort:** ~1 week for a working prototype (parse → chunk with bbox →
render → highlight). **Impact: very high.** **Cost-efficiency: very high** — both
halves are permissively licensed and already written.

*Caveats to settle in the prototype:* page rotation (`/Rotate`), `CropBox` vs.
`MediaBox` origin, and OCR pages where the bbox comes from Docling's coordinate
space rather than ODL's — all three are real and all three are cheap to handle
if handled up front.

### 4.2 — The per-page extraction-confidence gate is the single most valuable pattern in this group [VERIFIED as implemented in ODL; the generalisation is INFERRED]

`replacementCharRatio >= 0.3 → route to OCR`
(`ContentFilterProcessor.java`, spec in
`docs/superpowers/specs/2026-03-16-cid-font-detection-design.md`) is one axis of
a pattern Eulen's book library needs on several: measure extraction quality
**per page**, cheaply, then route.

Eulen's version should add at minimum: characters-per-page floor (a scanned page
with no text layer), glyph-coverage against the page's declared script (an
Arabic page yielding Latin-only text is a shaping/ToUnicode failure), image-area
ratio, and tagged-vs-untagged. Each is nearly free to compute during the first
pass and each converts directly into a routing decision with a known cost.

Two supporting patterns travel with it, both worth adopting on their own:

- **Flag rather than delete** (`hidden text: true` when filtering is off) — keep
  the drop decision at the retrieval boundary, where context exists.
- **Publish your own precision/recall.** ODL's triage runs at ~42% precision /
  95% recall, meaning **55–58% of expensive backend calls are wasted** — and they
  say so in the repo. Eulen should instrument its routing the same way from day
  one, because that ratio *is* the ingestion cost model.

**Disposition:** adapt as idea. **Effort:** ~1 week for the multi-axis gate.
**Impact: very high** — it is the quality-per-dollar dial for the entire book
library. **Cost-efficiency: very high.**

### 4.3 — Arabic is the unresolved axis, and nothing in this group solves it on the parsing side [VERIFIED]

Consolidating the evidence:

| Component | Arabic / RTL status |
|---|---|
| `pdfcn` | **None.** Zero RTL/bidi/Arabic code; base-14 fonts only. [VERIFIED] |
| `takumi` (pdfcn's engine) | Box-direction RTL tested with **Latin** text; ships SIL Scheherazade Arabic fonts; `parley` implements UBA. Arabic *shaping* unverified. [VERIFIED / INFERRED] |
| `opendataloader-pdf` Java core | **None.** Every "Arabic" hit is Arabic *numerals*. No bidi. [VERIFIED] |
| `opendataloader-pdf` `[hybrid]` | `python-bidi 0.6.7` present **only** as a transitive dep of `easyocr` — i.e. Arabic support belongs to Docling/EasyOCR, not ODL. [VERIFIED, `uv.lock`] |
| `pypdf` | Ships an explicit **`rtl-text` extra** (`arabic-reshaper`). [VERIFIED] |
| `pdf.js` / `@anaralabs/lector` | **pdf.js implements the UBA** (`src/core/bidi.js`). Viewing, selecting, and searching Arabic works by delegation. [VERIFIED] |

**So: reading Arabic PDFs in the browser is a solved problem; parsing them into
high-quality retrieval chunks is not — not by either repo in this group.**

**The gating action is an experiment, not a decision.** 20–30 real scanned
Jordanian textbook pages plus 10 digital Arabic PDFs, through: ODL local, ODL
hybrid + `--ocr-lang ar`, Docling direct, and Surya. Score reading order, text
fidelity, and table structure, using `pdfplumber`'s char-level output as the
measurement harness. **Effort ~3–4 days. Impact: very high — it decides Eulen's
entire ingestion stack.** Nothing else in this report should be committed to
before that result exists.

This bears on the flagged **[OPEN]** Arabic-academic-source gap and, at a
distance, on the **[OPEN]** textbook copyright exposure (an Arabic ingestion
pipeline is only worth building if the corpus can be used). **Neither is
resolved here, and neither should be resolved by an implementation choice.**

### 4.4 — Choose Docling directly over `opendataloader-pdf`'s Java layer, unless the bbox contract and the filters prove decisive [INFERRED from verified facts]

The evidence:

- ODL's *own* benchmark rates docling (0.882 overall, 0.887 table, MIT) above
  ODL-local (0.831 overall, **0.489** table). [VERIFIED — README table.]
- ODL's #1 score (0.907) is achieved **by calling Docling**. [VERIFIED — hybrid
  mode is `DoclingFastServerClient` against a `docling[easyocr]` FastAPI server.]
- ODL costs Eulen a **JVM in a Python/FastAPI stack** plus a JVM spawn per
  `convert()` call. [VERIFIED, `runner.py`; README's repeated batching warning.]
- Docling is MIT, handles DOCX/PPTX/XLSX (which ODL explicitly does not), and its
  `docling-slim` extras allow installing exactly one OCR backend.
- For a **scanned** Arabic corpus, nearly every page routes to OCR anyway — which
  collapses the value of ODL's triage layer, its main structural contribution.

What ODL still uniquely offers: the **bounding-box-on-every-element output
contract** (§4.1), the **content-safety filters** (§2.7), **auto-tagging to
Tagged PDF**, and the **triage discipline** (§4.2, reusable as an idea without
the code).

**Disposition:** treat Docling as the presumptive primary and ODL as a
challenger that must earn the JVM. Decide on measured evidence from the §4.3
experiment plus a bbox-fidelity comparison — **do not decide on the benchmark
table.** **Effort:** folded into §4.3. **Impact: high.**
**Cost-efficiency: high.**

### 4.5 — `pdfcn` is not adoptable yet, but three of its ideas are, and its real deliverable is a warning about dependency age [VERIFIED]

`pdfcn` fails the bar in `CLAUDE.md` §6.3 on maturity, not on craft: a 9-day-old
registry over a 3-week-old npm package over a vendored 0.8.x Rust crate, with
zero RTL support and inline documentation that describes a renderer it does not
use (§1.8). For Writer's PDF export today, `@react-pdf/renderer` 4.6.1 (MIT,
8 years old) is the lower-risk choice; `takumi` itself (2.8k★, parley + krilla,
"selectable, searchable text with embedded subset fonts") is the more interesting
thing to track independently.

What to take now, each cheap and each independently useful:

1. **`inspect-pdf.ts`** as an upload pre-flight — page count, tagged, PDF/A/UA,
   outline, and **embedded-file detection** as a security signal. ~0.5 day, MIT,
   with the `/ObjStm` limitation documented in the port. **Cost-efficiency: high.**
2. **The renderer-agnostic document model** (`bases.ts`'s dual-base pattern) —
   design-time, ~0 marginal cost, and it is precisely what protects Eulen's
   export path from the dependency risk pdfcn itself embodies.
   **Cost-efficiency: very high.**
3. **Worker + zod-validated boundary + transferable `ArrayBuffer`** for any
   browser-side PDF work (`use-render-worker.ts` / `worker.ts`). ~1 day.
   **Cost-efficiency: high.**

And one thing to actively avoid: pdfcn previews PDFs through `<iframe>` and
`<object type="application/pdf">`, i.e. the **native browser viewer**. For
student-uploaded files in Library that is the wrong default — Eulen's viewer must
be a controlled pdf.js instance (§3.2.1), with `isEvalSupported: false` and no
automatic `/OpenAction` handling.

---

## Appendix — open items touched but deliberately not resolved

| Open item | How this report touched it |
|---|---|
| Provider/model pairing permanence | Not touched. Nothing here depends on it. |
| Context-window ceiling | Not touched. |
| Textbook copyright exposure | Referenced only as the reason the Arabic ingestion question has business weight (§4.3). **No legal opinion offered; nothing here designs around it as settled.** |
| Attachment-type allowlist | §1.12, §2.11 describe capability-and-risk *signals* (`inspectPdf`, `replacementCharRatio`, hidden-text flags, `/Filespec` detection) that would **inform** the list. **No list proposed, no type accepted or rejected.** |
| Arabic-academic-source gap (no public API found) | §2.6 and §4.3 add evidence that the *tooling* side is also weak for Arabic. **The gap is reinforced, not closed.** |
| MCP / connectors | ODL ships an MCP server (§2.10); flagged as out of MVP scope per `CLAUDE.md` §4.6 and marked reference-only. |
