# Nemotron transport repair and scoped verification

Status: attempt 1 failed live; attempt 2 prepared, not yet run. The user selected
preserving the model and investigating an equivalent supported request on 2026-10-15.

The first workload run returned seven HTTP 422 rejections for the old native
`multimodal_inputs` body. Its public per-model schema still lists that field, so
the schema alone did not establish operational support. The historical September
visual-quality measurements used the old native route and remain historical.

The [current OpenAPI reference](https://docs.deepinfra.com/api-reference/embeddings/openai-embeddings)
and [live specification](https://api.deepinfra.com/openapi.json), read 2026-10-15,
define an embedding input item as a list of text/image content parts. `input_type`
preserves query/document retrieval roles. The production DeepInfra visual client
now uses this documented content-part form through `/v1/openai/embeddings`, with
the same model, image preparation, text truncation and role. Other hosts retain
their native transport. Local tests verify both roles, transport ownership and
per-request timeouts. The live result must still verify model identity, receipt
usage and the existing 2048-dimensional index contract.

Attempt 1, [run 38653681585](https://github.com/aimware-ai/eulen-backend/actions/runs/38653681585)
at `cfa9a30`: the text query succeeded (11 tokens, 2048-d). The page sent with
`input_type: "document"` returned HTTP 405 "Model nvidia/llama-nemotron-embed-vl-1b-v2
does not accept image input" (`visual-38653681585-1.jsonl`). The model vendor's
[API reference](https://docs.nvidia.com/nim/nemo-retriever/embedding/2.0/reference.html)
states "Images are document inputs. Use `input_type: "passage"` or omit
`input_type`", and DeepInfra's schema describes `passage` as the role controlling
the VL `passage: ` prefix. The client now sends the document role as `passage`;
queries stay `query`. Omitting the role is not used, because it would drop the
prefix of the measured `visual_text` formulation. The native single `image` field
is not an equivalent: it carries neither page text nor role, it failed in
September ("You must pass at least one prompt"), and image-only ranking was
significantly worse than text on recall@5/@10 in both pixel experiments.

Prepared diagnostic: `tools.stop_visual` executes exactly two calls through the
production client at production render settings (1536 px, JPEG 90, 8,000 text
characters): one query and one rendered synthetic full text page plus its text.
The page's data URI exceeds eight times the 10,240-token context, so a 200 with
more tokens than the query and fewer than the context proves the provider read
pixels rather than tokenising the URI as text (the September failure mode).
This checks transport, not semantic retrieval quality or stopping acceptance.
It retains raw requests/responses/vectors, timestamps and provider usage. No
provider retries occur inside a run. Prior attempts count toward the same cap;
missing usage retains a full-context bound.

Approved on 2026-10-15: **$0.01** aggregate across all diagnostic attempts. At
10,240 tokens maximum per call and [$0.01/M tokens](https://deepinfra.com/nvidia/llama-nemotron-embed-vl-1b-v2/api),
the conservative two-call bound is **$0.00020480**. Attempt 1 retains
$0.00010251 (the rejected call keeps its full bound), so attempt 2 is bounded at
$0.00030731 cumulative. Runner charges are separate.
This is a separate diagnostic scope from the existing $2 workload approval.

After approval, dispatch `ci.yml` with `stop_evaluation=visual`,
`stop_budget_usd=0.01` and explicit affected tests. The provider job waits for
the selected tests and type checking. Only scoped GitHub Actions may execute it.
Its receipt scope rejects generation, Qwen embeddings and reranking; the workload
receipt scope independently rejects this visual-only diagnostic model.
