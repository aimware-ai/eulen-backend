# `deepseek_v4_tokenizer.zip` — provenance

DeepSeek's published tokenizer for the V4 models the chat route serves, as DeepSeek ships it for
counting tokens offline (`https://api-docs.deepseek.com/quick_start/token_usage.md`).

| | |
|---|---|
| Source | `https://cdn.deepseek.com/api-docs/deepseek_v4_tokenizer.zip` |
| Retrieved | 2026-12-15 |
| Archive SHA-256 | `e7310d1dafe0a86d8a5629fe78a7c763760f651db9b8682718a1781dcd6fe495` |
| `deepseek_v4_tokenizer/tokenizer.json` SHA-256 | `89085f12ef79460ac5f66d1119325ddfc694b4ab209d80bbd81d35f081dc9614` |
| Contents | `tokenizer.json` (6.4 MB, read by the `tokenizers` package), `tokenizer_config.json`, and DeepSeek's four-line `transformers` example, unmodified |

Kept as the archive rather than extracted, so the bytes are exactly the ones DeepSeek published and
the digest above can be checked against a fresh download. Read by `tools/deepseek_probe.py`, which
measures whether it counts what the route bills (`eval/launch/deepseek_api_contract.json`,
`tokenizer`).
