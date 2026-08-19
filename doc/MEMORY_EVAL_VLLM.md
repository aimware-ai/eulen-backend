# vLLM Evaluation — Memory Architecture & Adjacent Inference Infrastructure

> **SUPERSEDED (this document's §2/"adjacent inference infrastructure" findings only — its
> memory-layer conclusions in §3+ are unaffected).** This document's premise was Eulen's then-
> committed architecture: a single fine-tuned Qwen checkpoint, self-hosted on RunPod. That
> commitment has been removed by founder decision (`AIMWARE_CONCEPT.md` §4.2.1,
> `EULEN_UNIT_ECONOMICS.md` §13) — Eulen now runs on a managed third-party inference provider
> serving an existing model, not a self-hosted fine-tune. Every vLLM-on-RunPod finding below
> (and the "worth flagging to whoever designs Eulen's production inference-serving layer"
> verdict) no longer applies: there is no self-hosted deployment for vLLM to serve. Preserved as
> the original, source-verified research record — not corrected in place — should self-hosting
> ever be reconsidered for unrelated reasons in the future.

**Status:** Source-verified technical research, evaluating whether vLLM (the open-source
inference-serving engine) has any bearing on Eulen's **contextual memory layer**
(`AIMWARE_CONCEPT.md` §4.5.3 — persisting long-term user facts/preferences and cross-
conversation history, exact persistence mechanism explicitly `[OPEN]`) and its binding UX
constraint that memory be a **visible, editable panel of discrete, inspectable facts**, not an
opaque blob (`EULEN_UX_BLUEPRINT.md` §6.6). Also evaluates vLLM against adjacent, already-
decided infrastructure facts: the shared 128K–200K context budget across system prompt,
user-specific prompt, RAG passages, memory output, and history (`AIMWARE_CONCEPT.md` §4.2.3);
committed production inference on **RunPod** serving a single fine-tuned Qwen3-family ~27B
checkpoint (§4.3.5, §4.14); Python/FastAPI backend; and the queueing-over-hard-failure
requirement at hundreds of concurrent users (§4.14).

**Method:** All claims below are sourced via `WebSearch`/`WebFetch` against vLLM's official
documentation (`docs.vllm.ai`), its GitHub repository, RunPod's official documentation and
the official `runpod-workers/worker-vllm` template, and one open GitHub RFC issue used because
it is the primary source for an unresolved design question. No live interactive browser
automation was used; all research was stateless, run in parallel with other research threads.
Every factual claim is marked **Observed** (directly sourced, cited) or **Inference** (this
document's own reasoning connecting sourced facts to Eulen's requirements) — never presented
as fact without a citation. This document does not make architecture decisions; per
`AIMWARE_CONCEPT.md`'s decision-tag discipline, the memory-persistence mechanism stays
`[OPEN]` regardless of this document's findings — this is an input to that future decision,
not a resolution of it.

---

## Part 1 — What vLLM actually is

**Observed.** vLLM's own description: *"vLLM is a fast and easy-to-use library for LLM
inference and serving,"* originally developed at UC Berkeley's Sky Computing Lab and now
maintained by "many dozens of academic institutions and companies from over 2000 contributors"
([docs.vllm.ai](https://docs.vllm.ai/en/latest/); [github.com/vllm-project/vllm](https://github.com/vllm-project/vllm)).

**Observed — core mechanism.** Its headline optimization is **PagedAttention**: *"efficient
management of attention key and value memory,"* which "cuts the KV cache into small blocks,"
inspired by OS virtual-memory paging, to eliminate the padding/fragmentation waste of
pre-allocating one contiguous KV-cache buffer per sequence
([vllm.ai](https://vllm.ai/); [PagedAttention & vLLM slides, Woosuk Kwon](https://llmsystem.github.io/llmsystem2025spring/assets/files/llmsys-22-vLLM_woosuk_kwon-1f34697dbb1a1fb5b798daf6eff14b67.pdf)).
vLLM's own figure is throughput gains "up to 24 times" over naive serving on the
optimizations this enables.

**Observed — full feature surface**, from the official docs' own feature list
([docs.vllm.ai/en/latest](https://docs.vllm.ai/en/latest/)):
- *"Continuous batching of incoming requests, chunked prefill, prefix caching"*
- Quantization: *"FP8, MXFP8/MXFP4, NVFP4, INT8, INT4, GPTQ/AWQ, GGUF, compressed-tensors"*
- Distributed serving: *"Tensor, pipeline, data, expert, and context parallelism for
  distributed inference,"* plus disaggregated prefill/decode/encode
- API surface: *"OpenAI-compatible API server, plus Anthropic Messages API and gRPC support"*
- 200+ supported model architectures, including decoder-only, MoE, multimodal, and embedding
  models, via Hugging Face-format weights

**Verdict for this section: vLLM is a model-serving engine — the layer that takes a loaded
model and a stream of inference requests and executes them efficiently on GPU hardware.** It
has no concept of "users," "conversations that persist," "facts," or "preferences" as durable
application state. Nothing in its documented scope resembles a database, a memory store, or an
application-layer session abstraction. This framing is load-bearing for both parts below.

---

## Part 2 — Relevance to the memory/persistence architecture question

### 2.1 Automatic Prefix Caching (APC) — what it is, precisely

**Observed.** vLLM's design doc states plainly what is cached: *"we cache the kv-cache blocks
of processed requests, and reuse these blocks when a new request comes in with the same
prefix as previous requests"* ([docs.vllm.ai/en/stable/design/prefix_caching](https://docs.vllm.ai/en/stable/design/prefix_caching/)).
Caching is hash-based: each block's hash is derived from "the parent block's hash value," the
"token IDs within that block," and optional metadata (LoRA IDs, multimodal input hashes, an
optional per-request `cache_salt`). Only **full** blocks are cached — partial blocks are not.

**Observed — the two use cases the docs themselves name:** (1) repeatedly querying the same
long document with different questions, and (2) multi-round chat, where instead of
reprocessing the entire chat history each turn, "APC allows vLLM to reuse the processing
results of the chat history across all future rounds of conversation"
([docs.vllm.ai/en/v0.18.0/features/automatic_prefix_caching](https://docs.vllm.ai/en/v0.18.0/features/automatic_prefix_caching/)).
This is the closest thing vLLM has to "remembering" a conversation.

**Observed — this is explicitly framed as a pure performance optimization, not a semantic
mechanism:** *"prefix caching is almost a free lunch and won't change model outputs"* — it
exists solely to avoid redundant prompt computation, not to preserve meaning
([same source](https://docs.vllm.ai/en/stable/design/prefix_caching/)).

**Observed — lifecycle and eviction.** Cached blocks live in GPU memory only, for the
lifetime of the serving process's block pool; "when a request is finished, we free all its
blocks if no other requests are using them," and under memory pressure the system applies
**LRU eviction** ("when the head block of the free queue is cached, we have to evict the block
to prevent it from being used by other requests"). **No disk persistence occurs** in vanilla
vLLM APC — a process restart clears it entirely.

**Observed — extending the cache lifetime is possible via a separate project, LMCache**,
which offloads KV-cache blocks from GPU to CPU memory, disk, or a shared remote cache server,
and is explicitly positioned so that "a server restart does not wipe the cache," unlike
vLLM's own `--swap-space` ([docs.lmcache.ai](https://docs.lmcache.ai/kv_cache/local_storage.html);
[production-stack tutorial](https://github.com/vllm-project/production-stack/blob/main/tutorials/05-offload-kv-cache.md)).
This is a third-party integration, not vLLM core.

### 2.2 Why this does not satisfy Eulen's memory requirement — reasoning, not just a scope note

**Inference.** Weighed directly against `EULEN_UX_BLUEPRINT.md` §6.6's binding constraint —
memory as "discrete, inspectable, editable facts" the student can view and edit in a panel —
prefix caching (with or without LMCache) fails on every axis that matters:

- **Not discrete facts.** A cached KV block is a tensor blob of attention key/value activations
  for a specific token span computed by a specific model. It has no semantic structure a UI
  could enumerate as "the student's major is Computer Engineering" — it cannot be rendered,
  listed, or edited as a fact, because it was never a fact; it is a numeric artifact of one
  forward pass.
- **Not exact-match tolerant.** APC's hash keys on the *exact token sequence* of the prefix
  (Observed, §2.1). A user editing one stored preference, or the memory-summarization step
  producing a differently-worded version of the same fact, invalidates the entire cached
  prefix from that point forward — this is the opposite of the update-and-persist behavior an
  editable memory panel needs.
- **Tied to one model/session process, not a durable store.** Even LMCache's disk tier is
  addressed by content hash of the token sequence, keyed to a specific model's tokenizer and
  weights; it is not a queryable store a backend could read from or write structured facts
  into. It cannot be inspected or edited independent of running that exact model.
- **Solves a different problem than the one named in §4.5.3.** The concept document's memory
  layer needs to *decide what to keep, extract it as structured/summarized content, and feed
  it into the shared context budget deliberately* (§4.2.3's prioritization requirement). APC
  answers "how do I avoid recomputing tokens I already computed," which is orthogonal —
  Eulen's memory layer will produce **text** (facts, summaries) that gets inserted into a
  prompt; whether that resulting prompt then hits a warm or cold KV cache is a serving-layer
  performance detail happening *after* the memory-architecture decision, not a mechanism for
  making that decision.

**Verdict: essentially nothing.** vLLM (with or without LMCache) offers no feature that
functions as, or could be adapted into, a semantic memory store, a facts database, or
anything exposable as an editable panel. Prefix caching can make *replaying a long, unchanged
history cheaper at inference time* once the memory layer has already decided what belongs in
context — a downstream performance detail, not an architectural input to §4.5.3's `[OPEN]`
persistence-mechanism question. Any engineer choosing among embedding stores, structured fact
extraction, or a hybrid for that `[OPEN]` item gets no usable signal from vLLM's feature set.

---

## Part 3 — Relevance to Eulen's production inference-serving layer (independent of memory)

This is a materially different question: not "does vLLM help with memory" but "is vLLM a
plausible choice for the thing that actually runs the model in production."

**Observed — fit against Eulen's committed shape.** `AIMWARE_CONCEPT.md` commits to a single
fine-tuned base model (Qwen3.8-Max-27B-derived) served in production on RunPod, for hundreds of
concurrent users. Matched against vLLM's documented feature set (Part 1):

- **Continuous batching + PagedAttention** directly targets the throughput problem of serving
  one model to many concurrent requests efficiently on shared GPU memory — the exact shape of
  "hundreds of concurrent users, one model" (§4.14).
- **Quantization support** (FP8/INT8/INT4/GPTQ/AWQ/GGUF, Observed §1) is relevant if a ~27B
  model needs to fit a target RunPod GPU tier more cheaply — a real, live lever for that
  deployment, not a hypothetical.
- **Tensor/pipeline parallelism** (Observed §1) is the standard path to running a 27B-class
  model across multiple GPUs if a single GPU's memory is insufficient at the desired batch
  size/context length — directly applicable given the 128K–200K context commitment (§4.2.3),
  which is unusually large and KV-cache-memory-hungry at that model size.
- **OpenAI-compatible API server** (Observed §1) is directly convenient for a Python/FastAPI
  backend: FastAPI can proxy or wrap an OpenAI-schema endpoint with minimal client-side
  translation work, and the ecosystem of tooling built against that schema is large.

**Observed — RunPod support is real and official, not a stretch.** RunPod publishes an
official get-started guide for vLLM specifically
([docs.runpod.io/serverless/vllm/get-started](https://docs.runpod.io/serverless/vllm/get-started)),
and maintains the template itself at `github.com/runpod-workers/worker-vllm`. That page states:
*"The vLLM worker supports most models available on Hugging Face, including: Llama 3, Mistral,
Qwen3, OpenChat, Gemma, DeepSeek-R1, Phi-4"* and permits substituting *"any compatible model"*
referencing vLLM's own model-support list.

**Observed — the RunPod template supports custom/private fine-tuned weights**, not only stock
public checkpoints, via three documented mechanisms
([github.com/runpod-workers/worker-vllm](https://github.com/runpod-workers/worker-vllm/blob/main/README.md)):
a `MODEL_NAME` env var accepting *"local folder or Hugging Face repo ID"*; an `HF_TOKEN`
Docker secret or runtime env var for gated/private HF repos; and baking the model into a
custom Docker image at build time. This matters specifically because Eulen's model is a
private, in-house fine-tuned checkpoint, not a public stock model — the template's private-
model path is the one Eulen would actually use. The same template exposes
`TENSOR_PARALLEL_SIZE` (multi-GPU) and a `QUANTIZATION` env var (`awq`, `gptq`, `squeezellm`,
`bitsandbytes`), and serves an OpenAI-compatible endpoint at
`https://api.runpod.ai/v2/<ENDPOINT_ID>/openai/v1`.

**Observed — architecture-level model support, with one honest gap.** vLLM documents Qwen3
dense-model support at released sizes 0.6B/1.7B/4B/8B/14B/32B, plus Qwen3 MoE variants
([search results synthesizing vLLM's supported-models docs](https://docs.vllm.ai/en/latest/models/supported_models/)).
**27B is not among the publicly documented stock Qwen3 release sizes** found in this research.
**Inference, not verified fact:** vLLM's model support is keyed to matching a supported
*architecture class* (the `architectures` field in a model's `config.json`) rather than to any
specific parameter count — a custom-trained 27B checkpoint sharing the Qwen3 dense-model
architecture would be expected to load under vLLM's existing Qwen3 model class without new
vLLM code, the same way any fine-tune of a supported base architecture does. This is a
reasonable technical expectation, not something found stated explicitly for a 27B Qwen3
variant in official docs — flagged as a gap rather than asserted as confirmed.

**Verdict for this section: yes, worth flagging.** vLLM is a realistic, well-supported,
officially-documented-on-RunPod candidate for Eulen's production serving framework —
independent of and unrelated to the memory question. It directly addresses documented needs
(continuous batching for concurrency, quantization for cost/memory fit, tensor parallelism for
a large context window at 27B scale, an OpenAI-compatible surface for the FastAPI backend to
consume) and RunPod's own official worker template is built specifically around it, with
documented support for exactly the private-model deployment path Eulen needs. This is squarely
a decision for whoever designs Eulen's inference-serving layer to evaluate against
alternatives (e.g., TGI, TensorRT-LLM, SGLang) — this document does not make that choice, and
per `AIMWARE_CONCEPT.md`'s tagging discipline, the inference-serving framework is not a
decision recorded anywhere in the concept document, so it should be treated as open unless a
founder has decided otherwise elsewhere.

---

## Part 4 — The queueing requirement (§4.14) and vLLM's scheduler

**Observed — vLLM does have an internal request scheduler**, with a `WAITING` queue for
pending requests and a `RUNNING` queue for sequences currently occupying GPU batch slots; a
request moves from waiting to running once scheduled for prefill, gated by `max_num_seqs`
(default 1024 in recent v1 releases) — the cap on sequences per scheduling iteration
([Understanding vLLM Scheduling, Audrey Wang](https://audreywongkg.medium.com/understanding-vllm-scheduling-token-budgets-chunked-prefill-and-policies-2c879e3980e3);
corroborated by [vllm.core.scheduler docs](https://docs.vllm.ai/en/v0.10.1/api/vllm/core/scheduler.html)).
This is real, and it is exactly the mechanism continuous batching (Part 1/3) depends on.

**Observed — this internal queue has no documented admission control or backpressure.**
The open GitHub RFC on this exact gap states the waiting queue *"is implemented as an
unbounded deque residing in CPU memory"* and *"the queue length may grow indefinitely if users
do not actively cancel their requests,"* creating "risk of excessive memory consumption and
out-of-memory failures during service overload"
([github.com/vllm-project/vllm/issues/18826](https://github.com/vllm-project/vllm/issues/18826)).
The proposed fix — a `--max-waiting-queue-length` flag that would reject overflow requests with
HTTP 503 — **is not merged**; the issue remains open with a "keep-open" label, and the linked
PRs (#39492, #27064) are open, not landed, as of this research.

**Inference.** This means vLLM's scheduler solves a narrower problem than §4.14's requirement.
vLLM's `WAITING`/`RUNNING` split governs *which already-admitted requests get GPU time this
tick* — a fair, efficient in-engine scheduling policy. It does not govern *whether a new
request should be admitted at all* under sustained overload, does not expose queue position or
estimated-wait information to a caller, and has no documented mechanism to shed or defer load
gracefully at the boundary the concept document cares about (never hard-failing under
saturation). Building the actual user-facing behavior §4.14 asks for — bounded admission,
graceful queueing UX, backpressure signaling to the FastAPI layer — is therefore an
**application-layer concern regardless of which serving engine is chosen**: it has to be built
in front of vLLM (a gateway, a request broker, a rate limiter with its own bounded queue), not
inherited from it. Choosing vLLM does not discharge the queueing requirement; it only makes the
GPU-side batching underneath that queue efficient.

**Verdict for this section:** vLLM's scheduler is relevant background context (it's the reason
continuous batching works at all, and its `max_num_seqs`/chunked-prefill knobs are things an
application-layer queue would need to tune around), but it is not a solution to §4.14's stated
requirement. That requirement remains squarely something Eulen's own backend must implement,
independent of the serving-engine choice.

---

## Verdicts

**(a) Is vLLM relevant to the memory-architecture question specifically?**
**No — only tangentially, through automatic prefix caching, and that tangential connection
should not be overstated.** Prefix caching is a real, documented, well-designed feature for
reducing redundant computation on repeated or shared token prefixes (§2.1), and it does apply
in principle to the "reprocess a long conversation history every turn" pattern the concept
document's own memory layer will produce. But it operates on opaque KV tensors keyed by exact
token hash, not on structured facts; it has no notion of editing, and any edit invalidates the
cache rather than updating a fact; it persists only for a process's lifetime (or, with the
separate LMCache project, on local disk/CPU — still not a queryable store); and it activates
*after* the memory layer has already decided what to include in the prompt, contributing
nothing to that decision. It cannot inform, and should not be treated as informing, the
`[OPEN]` choice of memory-persistence mechanism (embedding store, structured fact extraction,
or hybrid) named in `AIMWARE_CONCEPT.md` §4.5.3, nor does it satisfy `EULEN_UX_BLUEPRINT.md`
§6.6's requirement for a visible, editable facts panel. That requirement needs an actual
application-level data store; vLLM does not compete in that space and was never designed to.

**(b) Is vLLM worth flagging to whoever designs Eulen's production inference-serving layer,
independent of memory?**
**Yes.** Given the committed shape — RunPod production inference, a single fine-tuned ~27B
Qwen3-family checkpoint, a 128K–200K shared context budget, hundreds of concurrent users, and a
Python/FastAPI backend — vLLM is a serious, realistically-fitting candidate: RunPod maintains
an official vLLM worker template with documented support for private/custom fine-tuned weights
(the exact deployment shape Eulen needs, not a stock public model), and vLLM's own feature set
(continuous batching, PagedAttention, broad quantization support, tensor parallelism, an
OpenAI-compatible API surface) addresses real, already-decided constraints directly. The one
open gap found is that 27B is not among vLLM's publicly documented stock Qwen3 release sizes —
expected to be a non-issue for a custom checkpoint sharing the same architecture class, but not
independently confirmed in official docs, and flagged as such rather than asserted. Separately,
vLLM's internal scheduler does not discharge the §4.14 queueing-over-hard-failure requirement
on its own (Part 4) — that still needs an application-layer admission/queueing component
regardless of serving-engine choice. This document does not choose vLLM over alternatives
(TGI, TensorRT-LLM, SGLang, etc.); it establishes that vLLM belongs in that evaluation set, and
leaves the actual selection to whoever designs Eulen's inference-serving layer.
