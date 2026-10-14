# Nemotron transport repair and scoped verification

Status: local contract tests pass; live verification has not run. The user selected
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

Prepared diagnostic: `tools.stop_visual` executes exactly two calls through the
production client: one query and one rendered synthetic text page plus its text.
This checks transport, not semantic retrieval quality or stopping acceptance.
It retains raw requests/responses/vectors, timestamps and provider usage. No
provider retries occur inside a run. Prior attempts count toward the same cap;
missing usage retains a full-context bound.

Approved on 2026-10-15: **$0.01** aggregate across all diagnostic attempts. At
10,240 tokens maximum per call and [$0.01/M tokens](https://deepinfra.com/nvidia/llama-nemotron-embed-vl-1b-v2/api),
the conservative two-call bound is **$0.00020480**. Runner charges are separate.
This is a separate diagnostic scope from the existing $2 workload approval.

After approval, dispatch `ci.yml` with `stop_evaluation=visual`,
`stop_budget_usd=0.01` and explicit affected tests. The provider job waits for
the selected tests and type checking. Only scoped GitHub Actions may execute it.
Its receipt scope rejects generation, Qwen embeddings and reranking; the workload
receipt scope independently rejects this visual-only diagnostic model.
