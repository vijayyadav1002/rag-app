# RAG App Improvement Plan — Query Logging & Measurement

**Date:** 2026-12-10
**Status:** Draft for review
**Context:** Review of rag-app pipeline found strong retrieval architecture but a thin measurement layer. This plan addresses the highest-leverage gap: no record of real user queries, so every future change is unmeasurable.

---

## 1. Problem

The eval harness (`src/eval.py`) runs twenty hand-labeled queries against a synthetic Northwind corpus. That is useful for regression but says nothing about what real users actually ask, whether answers satisfy them, or where retrieval fails in production.

Without a query log, improvements to chunking, reranking, or hybrid fusion are guesses. The four-column eval can tell you when the reranker *hurts* on synthetic data; it cannot tell you whether hybrid search wins on the questions people actually type.

## 2. Goal

Capture every production query with enough context to turn real usage into a living benchmark:

- The raw question text
- The rewritten standalone query (multi-turn path)
- Retrieved passage IDs and scores from each retrieval stage (lexical, vector, fused, reranked)
- The confidence-gate decision (rerank accepted vs. vector fallback)
- The generated answer and its citations
- A follow-up signal: did the user ask another question in the same session within N minutes (proxy for dissatisfaction or curiosity)
- Optional: explicit thumbs up/down on the answer

## 3. Design

### 3.1 Storage

Append-only JSONL file, one record per query. Path: `data/query_log.jsonl` (gitignored — it grows and may contain user content; keep it out of the repo, mirror the pattern used for index artifacts).

Schema per line:

```json
{
  "ts": "2026-12-10T14:22:01Z",
  "session_id": "...",
  "question_raw": "...",
  "question_rewritten": "...",
  "retrieval": {
    "lexical_top": [{"id": "...", "score": 0.0}],
    "vector_top": [{"id": "...", "score": 0.0}],
    "fused_top": [{"id": "...", "score": 0.0}],
    "rerank_top": [{"id": "...", "score": 0.0}],
    "gate": "rerank_accepted" | "vector_fallback"
  },
  "answer": "...",
  "citations": ["..."],
  "followup_within_10m": false,
  "feedback": null
}
```

Keep the schema versioned with a top-level `"v": 1` field so it can evolve without breaking readers.

### 3.2 Instrumentation point

Hook in `src/server.py` at the `/ask` handler, after generation completes and before the response is returned. One function, `log_query(record)`, called from a single place. Do not scatter logging across `retrieve.py` or `generate.py` — the server layer is the only place that sees the full request-response cycle including session identity.

The log write must be non-blocking for the user-facing response. Use a background thread or `asyncio.to_thread` so a slow disk write cannot delay the answer. Failures in logging are swallowed with a warning log line — logging must never break the chat.

### 3.3 Follow-up signal

On each new query, check whether the same `session_id` had a query in the last ten minutes. If yes, set `followup_within_10m: true` on the *previous* record (rewrite that line) or, simpler and append-only-safe, set it on the *current* record as `prior_followup: true`. Prefer the append-only approach; rewriting JSONL lines is fragile.

### 3.4 Feedback endpoint

Add `POST /feedback` accepting `{"session_id": "...", "ts": "...", "vote": "up" | "down"}`. The PWA renders thumbs on each answer; the click posts here. The feedback writer matches on session_id + approximate timestamp and patches the corresponding log line. If no match is found within a tolerance window, the vote is dropped with a warning — do not block or error to the user.

## 4. Turning the log into a benchmark

### 4.1 Weekly export script

New script `src/export_benchmark.py`:

- Reads `query_log.jsonl`
- Deduplicates near-identical questions (simple normalized-text clustering is enough for v1)
- Outputs `data/benchmark_from_usage.jsonl` in the same format `eval.py` already consumes
- Flags questions where `gate == "vector_fallback"` — these are the candidates most likely to be retrieval failures worth inspecting by hand

### 4.2 LLM-as-judge scoring

Extend `src/eval.py` with an optional judge pass: for each logged question, ask the LLM (separate from the generation model if possible) to score the answer 1–5 for faithfulness to the retrieved passages and relevance to the question. Store scores alongside the log records. This is the missing answer-level metric identified in the review.

### 4.3 Cadence

- Run the export + judge pass weekly
- Review the bottom-scoring 10% by hand; each one becomes either a corpus gap (add the document), a chunking bug, or a retrieval-stack issue
- Track a rolling "percent of real queries with gate == rerank_accepted" as a health metric

## 5. Secondary improvements (queued, not this PR)

These were identified in the review but are deliberately out of scope for this change. Listed so they are not lost:

1. **Eval set growth** — expand beyond twenty synthetic queries to the usage-derived benchmark (this plan's output). Add multi-hop and adversarial cases.
2. **FAISS index upgrade** — move from flat index to HNSW with scalar quantization when corpus exceeds ~50k chunks. Not needed at current size.
3. **BM25 stemming** — add a stemmer (Snowball) to `src/lexical.py`. Small change, measurable via the new benchmark.
4. **Chunk size tuning** — the 800-char ranking window with full-section expansion works but forces the expansion path on many answers. Test 1200-char windows against the usage benchmark before changing.
5. **server.py modularization** — split auth, media staging, review workflows, and rebuild orchestration out of the 135 KB monolith. Do as a dedicated refactor PR after the logging lands, since logging touches this file and the two changes would conflict.

## 6. Acceptance criteria

- [ ] Every `/ask` response appends exactly one JSONL record; zero records lost under concurrent requests (test with 20 parallel calls)
- [ ] Response latency increase from logging is under 5 ms p95 (background write)
- [ ] A query that triggers an exception in logging still returns a normal answer
- [ ] `export_benchmark.py` produces a valid eval-format file from a synthetic log
- [ ] Thumbs UI posts to `/feedback` and the vote appears on the matching log record
- [ ] No secrets or raw document text beyond what the answer already exposes; log is gitignored
- [ ] LEARNING.md updated with a short entry on why query logging precedes index optimization

## 7. Effort estimate

- Logging hook + schema + background write: ~4 hours
- Feedback endpoint + PWA thumbs: ~3 hours
- Export script + judge pass: ~3 hours
- Tests for concurrency and failure isolation: ~2 hours
- Docs: 1 hour

**Total: roughly two days**, shippable as one PR if kept tight, or split logging-first and benchmark-second.

## 8. Open questions

- Should session_id be a cookie or derived from the existing auth token? Cookie is simpler and survives page reloads.
- Retention: keep logs indefinitely for v1, or cap at 90 days? Indefinite is fine at this volume; revisit if the corpus grows past a million queries.
- Judge model: use the same model as generation or a cheaper one? Cheaper, for cost; faithfulness scoring does not need the strongest model.
