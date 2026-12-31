# ADR 0002: bge-m3 first, Qwen3-Embedding as the challenger

Status: accepted (2026-10-11) · Relates to: TRD §3, §10.2, §21.3 (embedding choice "after a bake-off on Rite's golden sets")

## Context
The TRD leaves the model open between Qwen3-Embedding and bge-m3, with a 1,024-dimension vector (`halfvec(1024)`).
Everything runs in Docker on **CPU-only servers** (no GPU, no DGX for this service). No hosted API may be used (BR-AI-01).

## Decision
Start with **BAAI/bge-m3** (about 570M parameters, natively 1,024-dim, long inputs) served by Text Embeddings
Inference (TEI) on CPU (ONNX runtime). Measured on 12 CPU cores: about 0.5 s per chunk when indexing, ~100 ms per query.
**Qwen3-Embedding-0.6B** (also natively 1,024-dim) is the challenger; larger Qwen3 sizes would need truncation.

**No cross-encoder reranker by default.** bge-reranker-v2-m3 measured 1.5-2 s per passage on this CPU (10 short
passages 7 s, 20 passages 14 s, 32 long ones over a minute), which is unusable for interactive search. Relevance is
instead judged by dense similarity with a calibrated bar (`aegis-kb calibrate`; on the sample golden set answerable
questions scored 0.52-0.70 and unrelated ones 0.24-0.41, so the bar is 0.45). The reranker code path stays (batching,
degradation, tests) for hardware that can run it.

The choice is reversible by design: every chunk stores `embed_model` and `embed_version`, the embedding cache is keyed
by `(model, version, content hash)`, and `aegis-kb reindex` builds, evaluates and atomically activates a new generation.

## The bake-off (run it before relying on a model)
1. `aegis-kb reindex --model Qwen/Qwen3-Embedding-0.6B --dim 1024 --version 2 --golden <golden> --product-id <id>`
   (set `--query-template` to the Qwen instruction prompt).
2. Compare Recall@10, MRR@10, similar-fix hit@5 and refusal rates with the same golden set; the gates are TRD §10.6.
3. Activate the winner with `--activate`.

The committed golden set (`packs/ritesync/golden`) has 26 answerable questions; the TRD wants 50+ per product before
release. Grow it from real thumbs-up/down feedback and resolved incidents.
