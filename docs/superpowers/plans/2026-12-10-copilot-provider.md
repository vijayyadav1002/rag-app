# RAG App Improvement Plan — GitHub Copilot Provider Support

**Date:** 2026-12-10
**Status:** Draft for review
**Context:** Review of `src/llm.py` confirmed the provider map covers anthropic, openai, ollama, and xai, plus any OpenAI-compatible endpoint via LLM_BASE_URL. GitHub Copilot is absent. This plan adds it as a first-class provider.

---

## 1. Problem

GitHub Copilot's model gateway (`api.githubcopilot.com`) is **not** OpenAI-compatible at the wire level, even though its request body format mirrors OpenAI's Chat Completions. Three things block a drop-in config:

1. **Auth is a two-step exchange.** A GitHub personal access token (PAT) or OAuth token must be exchanged for a short-lived Copilot session token (~30 min TTL) via `GET https://api.github.com/copilot_internal/v2/token`. The session token is what authenticates model calls. It must be refreshed before expiry.
2. **Required custom headers.** Every model request needs `Copilot-Integration-Id` (e.g. `vscode-chat`) and `X-GitHub-Api-Version` (e.g. `2022-11-28` or newer). The OpenAI Python SDK's default client does not send these.
3. **Model IDs differ.** Copilot serves models under its own catalog (gpt-4o, claude-sonnet-4.5, gemini-*, o3-mini, etc.) discovered via `GET /models`, not OpenAI's catalog.

The openai driver in llm.py reuses `openai.OpenAI(base_url=...)` — that path cannot inject the token-exchange step or the custom headers without a wrapper.

## 2. Goal

Add `copilot` as a provider in the PROVIDERS map so a user can run:

```
LLM_PROVIDER=copilot
LLM_MODEL=gpt-6-luna
GH_TOKEN=ghp_...
```

and get working generation and streaming with zero proxy software. The RAG pipeline, generate.py, and server.py must not change — llm.py remains the sole vendor boundary.

## 3. Design

### 3.1 Provider entry

```python
"copilot": {
    "driver": "copilot",   # new driver, not openai
    "base_url": "https://api.githubcopilot.com",
    "key_envs": ("GH_TOKEN", "COPILOT_TOKEN", "LLM_API_KEY"),
    "default_model": None,  # resolved from /models at startup
    "default_key": None,
},
```

`default_model` is None because Copilot's catalog is account- and plan-dependent; hardcoding a model ID risks a 404. Startup resolves the first chat-capable model, with an override via LLM_MODEL.

### 3.2 Token exchange module

New private functions in llm.py (or a small `copilot_auth.py` if it grows past ~80 lines — prefer keeping it in llm.py for v1 since it's one GET + cache):

- `_copilot_exchange(github_token: str) -> tuple[str, float]` — GET `https://api.github.com/copilot_internal/v2/token` with `Authorization: Bearer <github_token>` and `X-GitHub-Api-Version: 2022-11-28`. Response JSON contains `token` and `expires_at` (epoch seconds). Return `(token, expires_at)`.
- Cache the session token in memory with a 5-minute safety margin before `expires_at`. On cache miss or expiry, re-exchange. Thread-safe via a lock (the existing code is sync; keep it sync).
- On exchange failure (401, 403), raise `LLMConfigError` with a message pointing at token scopes — Copilot needs the `copilot` scope or an OAuth token from the device flow. Do not retry blindly.

### 3.3 Custom-header OpenAI client

The openai SDK allows default headers via the `default_headers` constructor arg. Build the client as:

```python
OpenAI(
    api_key=session_token,
    base_url="https://api.githubcopilot.com",
    default_headers={
        "Copilot-Integration-Id": "vscode-chat",
        "X-GitHub-Api-Version": "2022-11-28",
    },
)
```

This reuses the existing `_openai_complete` and `_openai_stream` functions unchanged — only `_copilot_client(settings)` differs from `_openai_client(settings)`. Wire it in `complete()` and `stream()` via `if settings.driver == "copilot":`.

### 3.4 Model discovery

- `_copilot_models(settings) -> list[str]` — GET `{base_url}/models` with the session token and custom headers. Parse `data[].id`. Filter to chat-capable entries (Copilot's catalog includes embedding-only models; exclude those with no chat capability flag).
- Call it from `load_settings()` when provider is copilot and LLM_MODEL is unset: pick the first chat model, log the full catalog to stderr like the ollama mismatch warning does.
- If LLM_MODEL is set but absent from the catalog, warn (same pattern as `warn_model_mismatch`) but do not hard-fail — Copilot's catalog can lag behind docs.

### 3.5 Env and docs

Update `.env.example` with a copilot block:

```
# --- GitHub Copilot (requires a GitHub PAT with copilot scope,
# or an OAuth token from the device flow)
# LLM_PROVIDER=copilot
# LLM_MODEL=gpt-6-luna   # recommended; unset auto-selects from /models
# GH_TOKEN=ghp_...
```

Update the error string in `load_settings()` to list `copilot` among known providers. Update README.md's provider table.

### 3.6 What this plan deliberately does not do

- **No official Microsoft Copilot SDK integration.** The `github.com/microsoft/copilot-sdk` package is a different product (agent framework with sessions, tools, and quota telemetry). It is Python-unavailable as a stable SDK at time of writing and would pull the RAG app into Copilot's agent lifecycle. Revisit only if GitHub ships a stable Python SDK with a plain chat-completions surface.
- **No local proxy recommendation as the primary path.** Community proxies (copilot-api, copilot2api, github-copilot-openai-bridge) work and expose OpenAI-compatible endpoints, but they add a running daemon, another auth surface, and version drift. The direct integration is fewer moving parts. A README note can mention proxies as a fallback for users who hit rate limits the direct path cannot solve.
- **No BYOK path.** Copilot's bring-your-own-key mode is for enterprise Copilot administration, not for this app.

## 4. Rate limits and quota

Copilot enforces per-account premium-request quotas that are separate from OpenAI's token billing. The plan adds:

- A startup log line stating that Copilot usage counts against the account's premium request quota, not an API key balance.
- On HTTP 429 from the gateway, surface a clear `LLMTruncatedError`-adjacent message (`Copilot rate limit hit; quota resets at <time>`) rather than a generic OpenAI error. Parse `x-ratelimit-reset` if present.
- No automatic fallback to another provider — fail loudly. Silent fallback would mask quota exhaustion.

## 5. Streaming

Copilot's chat completions endpoint supports SSE streaming in the same shape as OpenAI. The existing `_openai_stream` should work unchanged through the custom-header client. Acceptance test: run `python llm.py` equivalent stream call against a copilot-configured env and confirm token-by-token yield with cancel support.

## 6. Acceptance criteria

- [ ] `LLM_PROVIDER=copilot` with a valid GH_TOKEN produces a non-empty completion from `complete()`
- [ ] Streaming via `stream()` yields chunks and honors the cancel Event
- [ ] Session token is exchanged once and reused; a second call within the TTL makes zero token-endpoint requests (verify with a counter or log line)
- [ ] After simulated expiry (cached token with expires_at in the past), the next call re-exchanges automatically
- [ ] 401/403 from the token endpoint raises LLMConfigError naming the missing `copilot` scope
- [ ] 429 from the gateway produces the quota-reset message, not a raw SDK traceback
- [ ] Unset LLM_MODEL auto-selects from `/models`; set-but-missing LLM_MODEL warns to stderr
- [ ] `.env.example` and README provider table updated; `python llm.py` prints provider=copilot, driver=copilot, resolved model
- [ ] No changes to generate.py, retrieve.py, or server.py
  - Note (Dec 10, 2026, approved after QA review): generate.py may change only to catch LLMRateLimitError in the non-streaming path. retrieve.py and server.py stay unchanged.
- [ ] LEARNING.md entry on why Copilot needs a token exchange rather than a static key

## 7. Effort estimate

- Token exchange + cache + lock: ~2 hours
- Custom-header client wiring + model discovery: ~2 hours
- 429/401 messaging + startup logging: ~1 hour
- .env.example + README + LEARNING.md: ~1 hour
- Manual verification across complete and stream: ~1 hour

**Total: roughly one day**, one PR, no dependency on the query-logging plan (independent files).

## 8. Open questions

- Default `Copilot-Integration-Id`: `vscode-chat` is the documented value for IDE chat; a custom value like `rag-app` may be rejected by the gateway's allowlist. Test both; fall back to `vscode-chat` if custom is rejected.
- Should the provider also expose Copilot's Anthropic-compatible `/v1/messages` route for claude-* models served via Copilot? Out of scope for v1 — the openai driver path covers chat completions for all Copilot models including Claude.
- PAT vs device-flow OAuth: support PAT first (simpler, matches GH_TOKEN convention); device flow can be a follow-up if users report friction with fine-grained PATs lacking the copilot scope.
