+++
id = "knowledge-embed"
title = "Semantic knowledge recall (embedding blend)"
summary = "knowledge recall blends keyword and vector scores by default; vectors come from the local model host's qwen-proxy /v1/embeddings (Qwen3-Embedding-0.6B); silently falls back to keywords when unavailable."
expert = "gideon-dev"
paths = ["src/gideon/dev/embed.py"]
design = ["docs/design/knowledge-db.md"]
tests = ["tests/test_knowledge_embed.py"]
+++
- `embed.py`: stdlib client reusing `gateway.toml`'s base_url + gideon key, POST `/embeddings`; batches of 16
  (the proxy returns 400 for 64). Not configured / timeout / non-200 / bad format → `EmbedUnavailable`.
- `Store.recall(embedder=None)` uses no vectors by default (same for module-level `_rank`); CLI `knowledge recall`
  passes `http_embedder()`, `--no-embed` for keywords only. Blend = 0.5 × keyword score normalised by max +
  0.5 × cosine normalised by max.
- Any embedder exception in `_rank` falls back to keyword-only, ⛔ never surfaced as a user error. Card vectors are
  cached by text sha256 in the state dir's `embeddings.json`; unchanged cards aren't re-embedded and each recall
  only fills missing texts.
- Tests use fake embedders / connections only, no network. For acceptance check that `embeddings.json` is really
  written, not just that recall prints something (failure is silent).
