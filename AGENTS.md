# Rag-app

Minimal, framework-light RAG demo over synthetic Northwind documents (HR, IT, product FAQ, support runbook). Goal is to understand every pipeline stage, not wrap a library.

All code lives in `src/`. Run commands from that directory.

## Commands

| Command | Description |
|---------|-------------|
| `python3.12 -m venv .venv` | Create venv. Use 3.12, not 3.14 — `faiss-cpu` / `sentence-transformers` wheels lag on brand-new Python. |
| `./.venv/bin/pip install -r requirements.txt` | Install deps (`python-multipart` is required for library uploads) |
| `./.venv/bin/python build_index.py` | Chunk `DOCS_DIR` (default `docs/`), embed, persist FAISS index. Run once, and again whenever the corpus changes. |
| `./.venv/bin/python cli.py "your question"` | End-to-end Q&A (needs an LLM provider; see Environment) |
| `./.venv/bin/python server.py` | Installable PWA. Requires `LOCK_PASSWORD` or it exits before bind. Default http://127.0.0.1:8000 (`HOST` / `PORT` in `.env`). Ask at `/` (WebSocket), Library at `/library` (upload/delete under `DOCS_DIR`), Re-index on the library page (`build()` + `retrieve.reload()`). Same LLM env as CLI. |
| `./.venv/bin/python eval.py` | Retrieval recall@k: vector, ungated rerank, the confident gate, and hybrid |
| `./.venv/bin/python chunk.py` | Print chunk count and a sample of chunks |
| `./.venv/bin/python retrieve.py "query"` | Vector search, ungated rerank, confident order, and the hybrid pool; no LLM |

There is no lint, format, or deploy command. Do not add pytest. The test files, `src/test_query_log.py`, `src/test_copilot_provider.py`, and `src/test_multi_docs.py`, are stdlib `unittest`: run `python test_query_log.py`, `python test_copilot_provider.py`, and `python test_multi_docs.py` from `src/` (no model, index, or API key; `test_query_log.py` needs `fastapi`; the Copilot tests need `openai`).

## Tech stack

- Python 3.12, stdlib-style scripts (FastAPI only for the PWA/WebSocket UI; no LangChain/LlamaIndex)
- `sentence-transformers` — `nomic-ai/nomic-embed-text-v1.5` bi-encoder (`search_document:` / `search_query:` prefixes); `cross-encoder/ms-marco-MiniLM-L-6-v2` reranker
- `faiss-cpu` — `IndexFlatIP` on L2-normalized vectors (cosine via inner product)
- `anthropic` / `openai` — generation via `llm.py` (Anthropic Messages or OpenAI-compatible Chat Completions, including Ollama and xAI)
- `numpy` — embedding arrays as `float32`
- FastAPI + uvicorn + `python-multipart` — PWA/WebSocket UI and library uploads only
- `pypdf` — text layer of a PDF. A page with no text layer is OCR'd from its embedded images with the same RapidOCR caps (first frame, longest side 2048 px, white background). A page that already has text is not OCR'd. `pillow` and `rapidocr-onnxruntime` read text from png, jpg, jpeg, gif, and webp at Re-index. A picture with no words adds no chunks. A file that still yields zero chunks is indexed and badged no text extracted. The chat model does not see the image.

## Architecture

```
DOCS_DIR (default docs/*.md, *.pdf, and images, nested)
   │  chunk.py          markdown: split on ##, then the same windows
   │  media.py          PDF: text layer, else embedded-image OCR (same caps);
   │                    heading "{stem} > Page N". A page with text is not OCR'd
   │                    image: local OCR, heading "{stem} > Image", same windows
   ▼
build_index.py          embed → FAISS + pickle metadata (atomic index/.tmp)
   ▼
index/                  chunks.faiss, metadata.pkl, config.json
   │
retrieve.py             one query: RRF of vector top 20 and BM25 top 20 →
                        cross-encoder; rerank order only when best logit ≥ 0,
                        else vector order of that pool → top-4 for eval
   ▼
generate.py             follow-up → standalone question; up to 8 other wordings
                        fused, other files kept, one wikilink hop; grounded prompt
   ▼
llm.py                  Anthropic or OpenAI-compatible LLM
   ▼
cli.py                  argv question → printed answer + sources
eval.py                 recall@k: vector, ungated rerank, confident rerank, hybrid
server.py               PWA review queue writes DOCS_DIR on Approve; page Re-index → build() + retrieve.reload()
```

Pipeline data flow: markdown docs, PDF text layers, OCR of embedded images on a PDF page with no text layer, and image OCR text → `Chunk` dataclasses → normalized embeddings → FAISS → `RetrievedChunk` → numbered excerpts in the LLM prompt. A line that looks like `## ` inside a PDF page or an OCR result stays in the body.

The RAG brain is `chunk.py`, `lexical.py`, `build_index.build()`, `retrieve.py`, `generate.py`, `llm.py`, and `cli.py`. `server.py` transports, serves static files, holds the rebuild lock, and calls `build()` / `reload()`. It does not retrieve or prompt itself.

## Library and Re-index

Two-stage ingest: **Approve** writes `DOCS_DIR` (default `docs/`) and still does not rebuild. Search changes only after **Re-index**. The page button posts `POST /api/reindex` with no body (`build()` then `retrieve.reload()`) and still rebuilds everything. `POST /api/reindex` with `{"paths": [...]}` embeds those files only, copies the other vectors and the other digests, refuses an empty corpus without replacing the index, and falls back to a full `build()` when the faiss row count disagrees with the pickle. Upload and delete stage a proposal in `src/review/` immediately (gitignored, outside the corpus). Edit opens a live Markdown file and writes that proposal on Save draft, Format, or Approve. Format saves the textarea first, then calls the model. Notes are Markdown. PDF and images (png, jpg, jpeg, gif, webp) are allowed too. Word, `.txt`, and SVG stay out. Image and PDF bytes stage under `src/media_stage/` (gitignored), not in the review JSON body. The review list shows both. The website lock is one shared password in front of Ask and Library. The Approve button remains the human gate.

- Upload filenames are basenames; reject `..`, `/`, `\`, NUL, hidden segments, and a suffix that is not `.md`, `.pdf`, or an allowed image. Markdown must be UTF-8. An upload while a folder pill is selected is staged at `folder/basename`. List/delete/review use posix-relative paths (`hr/pto.md`) so nested files already on disk can be shown and removed; still reject `..`, absolute paths, and escapes outside `DOCS_DIR`, `src/review/`, or `src/media_stage/`.
- Markdown max **1 MB** (`MAX_UPLOAD_BYTES = 1_000_000`). Image and PDF max **50 MB** (`MAX_MEDIA_BYTES = 50_000_000`), checked before pypdf and before OCR. Max **20 files** per request (`MAX_UPLOAD_FILES = 20`). Multipart field name is `files`. One open proposal per path; a later submit replaces it.
- A Markdown upload runs `format_md.format_markdown` (`FORMAT_MAX_TOKENS = 4096`). Closed mermaid fences and image or PDF embeds are pulled out first and spliced back. A missing placeholder is a format error. A failure stores the raw text as a hand edit. **Save draft** is the override and does not call the model. Image and PDF uploads do not call the model.
- While rebuilding: Ask, upload, delete, and review mutations are locked (HTTP 409; WebSocket `{ "type": "error", "message": "Index is rebuilding. Try again when it finishes." }`). GET `/api/docs`, GET `/api/review`, and `/api/status` stay allowed.
- Relevant prompt text: after the passages are chosen, `prompt_excerpts()` expands a hit when `rerank_score >= RERANK_FLOOR` (`0.0`) and `>= max(returned scores) - RERANK_MARGIN` (`1.0`). `retrieve()` and `eval.py` still choose top 4. Ask chooses up to 6 passages, at most 2 per file, plus up to 4 notes named by a wikilink in those passages. The prompt then gets `section_text` (heading plus up to `SECTION_PROMPT_MAX = 4000` body characters). The margin uses the best score in the returned list, not whichever chunk is first. The trust gate restores vector order only when that best score is below 0, so a gated result expands nothing. Chunks with no rerank score stay windows. Two windows of the same file and heading collapse to one excerpt when they expand. Embedding and rerank still use the 800-character window. `eval.py` calls `retrieve()` directly and does not expand.
- `retrieve()` keeps rerank order only when the best logit is `>= RERANK_TRUST` (`0.0`). Below that it restores vector order and sets `rank_source` to `vector`. Scores stay attached. Neighbors are not dropped.
- Ask’s candidate pool for one wording is the RRF union of the vector top 20 and the BM25 top 20, capped at 20, then the same cross-encoder and the same gate. `answer` and `answer_stream` pass `hybrid=True` once per wording. A follow-up is still one standalone question first. That question is then rewritten into at most eight other wordings (`EXPAND_MAX_TOKENS = 320`). Each wording is searched. `fuse_many` unions the lists. A passage found only by another wording is kept. `diverse_passages` keeps at most two passages per file and six total. `linked_passages` adds at most four notes named by `[[...]]` in those passages, not `![[...]]`, and only when that note scores at least 0 or its name shares a question word. `eval.py` stays one query and top 4. `src/lexical.py` is Okapi BM25 with `k1 = 1.5` and `b = 0.75`. Tokens are `[a-z0-9]+` after lowercasing. RRF `k = 60`. A query with no tokens leaves the pool unchanged. The confident column is still the vector pool plus the gate, so the laptop-return miss stays visible in the ungated column.
- A live Markdown, PDF, or image file already in `config.json` `files` whose digest changed, or whose mtime is after `indexed_at` when no digest is stored, is `changed`. `GET /api/status` sets `stale` when any row is outside `{indexed, asset}`. Ask shows that note. Search still updates only on Re-index. A PDF page with no text layer is OCR'd from its embedded images with the same RapidOCR caps. A page that already has text is not OCR'd. A PDF that still yields zero chunks, or an image whose OCR finds no words, is indexed and badged no text extracted. The file stays in the corpus file list. A read, decrypt, or image-decode error raises `IndexBuildError` and does not replace the last good index. Only the first 100 PDF pages are indexed. Image OCR uses the first frame and downscales the longest side to 2048 px. “No text extracted.” is stored on that file row when a file yields zero chunks, and the page-cap sentence is appended when both apply. Those warnings are not retrieved prose.
- Empty corpus → `IndexBuildError("No chunks to index.")` → HTTP 400; live `index/` untouched.
- `build()` succeeds and `reload()` fails → HTTP 500 `"Index rebuilt on disk but failed to load. Restart the server."`

Library is `GET /library` (`library.html`), not a panel on Ask. The only extra HTML route is `/library`. Shell layout is `docs/superpowers/specs/2026-09-18-library-page-design.md` (it supersedes the same-page UI in `2026-09-18-pwa-library-reindex-design.md`; do not rewrite that file). Ask keeps conversations in this browser (`localStorage` key `ask-northwind-threads`, at most 40). The sidebar shows the current thread and recent ones. New chat starts another thread and leaves the previous one in that list. A one-time import reads the old `sessionStorage` key `ask-northwind-chat`. The server does not store transcripts. Do not add auto-reindex on upload, a server-side chat log, per-user accounts, OAuth, filesystem watchers, or further HTML routes. The master lock is the website auth. Retrieved context starts collapsed. The file name opens that file fullscreen (`GET /api/docs/{path}` for Markdown, `GET /api/media/{path}` for an image or PDF). Markdown can be edited in that dialog. Save draft and Format write a review proposal. Approve writes the live file. Search still changes only on Re-index. An image or PDF stays view-only. Library folder pills are the real top-level folders under `DOCS_DIR`. `[[target]]` and `[[target|label]]` open a resolved note in the preview. Ambiguous stems stay text. `![[note]]` and `![[note.md]]` stay text. `![alt](rel.png)`, `![[file.png]]`, and `![[file.pdf]]` render when the path is one safe corpus file. A PDF embed is a document frame. An Ask excerpt keeps its plain text and shows the image, PDF, or mermaid diagram beside it. `https` images stay links. Copy markdown returns the fence source.

## Key files

- `src/chunk.py` — `CHUNK_SIZE=800`, `CHUNK_OVERLAP=150`, `SECTION_PROMPT_MAX=4000`; split on `## ` first, then sliding window within a section; prefix each chunk with `{doc_title} > {heading}`; `section_text` holds the prompt expansion; `resolve_docs_dir()` / recursive `*.md`. `windowed_chunks` is the shared window cut. PDF pages and image OCR call it and do not split on `## `.
- `src/build_index.py` — atomic write via `index/.tmp/` then replace; `config.json` includes `files` and `indexed_at`; `build()` returns that config; reads `DOCS_DIR`. `rebuild_paths()` is the `{"paths": [...]}` re-index: it embeds those files only and copies the other vectors and the other digests
- `src/retrieve.py` — lazy-loads embedder, reranker, index, and pickled chunks into module globals; `reload()` re-reads FAISS and rebuilds the BM25 index without restarting; `_state_lock` around `_index`/`_chunks`; `RERANK_TRUST = 0.0` gates whether rerank order ships; `fuse_rrf` uses RRF `k = 60`; `fuse_many` unions Ask’s wording lists and `retrieve()` does not call it; `diverse_passages` and `linked_passages` are the Ask-only file spread and one wikilink hop; default `hybrid=False` is the vector pool (the confident column); `hybrid=True` is one wording’s fused pool; `prompt_excerpts()` applies `RERANK_FLOOR` / `RERANK_MARGIN` against the max returned logit and collapses same-heading windows when they expand
- `src/lexical.py` — Okapi BM25 over the chunk texts already stored with the FAISS metadata; `k1 = 1.5`, `b = 0.75`; tokens are `[a-z0-9]+` after lowercasing. A query with no tokens returns no lexical hits, so the pool stays the vector hits.
- `src/library.py` — safe markdown names; list/read/atomic write/delete under `DOCS_DIR` (does not rebuild the index); list state `changed` when the digest or mtime says the indexed file moved; images use the same indexed / changed / not_indexed states as PDFs; `chunk_count` from `metadata.pkl` when that file can be read
- `src/media.py` — image and PDF paths, staging under `src/media_stage/`, PDF text pages, and OCR of an empty PDF page’s embedded images with the same RapidOCR caps (`OCR_MAX_EDGE = 2048`, first frame, white background). A page that already has text is not OCR'd. A file that still yields zero chunks is indexed and badged no text extracted. `collect_corpus` / `collect_named` are the index plan. `open_media` reads one live file for `GET /api/media/{path}`. `open_staged_media` reads one staged blob for `GET /api/review/{path}/media`. Page extract and OCR stay private.
- `src/review.py` — proposal JSON under `src/review/`; stage, save draft, approve, reject. Media bytes are not stored in that JSON.
- `src/format_md.py` — LLM rewrite to one `#` title and `##` sections; rejects a bad result. `shield_layout` restores closed mermaid fences and embeds after the rewrite.
- `src/auth.py` — website password, session file (`src/sessions.json`), and login throttle. CLI scripts do not import it. `/render.js` and `/vendor/mermaid.min.js` are public GETs so the lock page and the service worker can load them. `/api/media/` is not public.
- `src/server.py` — FastAPI: `GET /`, `GET /library`, `GET /app.css`, `GET /render.js`, `GET /vendor/mermaid.min.js`, `WS /ws`, `GET/POST/DELETE /api/docs`, `GET /api/media/{path}`, `GET/PUT/POST/DELETE /api/review`, `GET /api/review/{path}/media`, `POST /api/reindex`, `GET /api/status`, PWA static routes. HTTP middleware checks the session cookie. Session routes are `POST /api/session`, `GET /api/session`, and `POST /api/session/logout`. The WebSocket reads that cookie. `drop_sockets` closes that token’s open sockets. `_listen_address()` reads `HOST` and `PORT` (default `127.0.0.1:8000`)
- `src/static/index.html` — Ask UI + top nav + service worker register (no library panel). Browser-local threads in the sidebar. Each turn keeps its excerpts, collapsed until expanded. A follow-up sends the committed questions and answers of the active thread. New chat starts a new thread. Source meta says `section` or `excerpt`, the heading, and the rerank logit when there is one. A turn can show `How this was retrieved` (the best logit, vector briefs, rerank briefs, and lexical briefs when BM25 returned hits). A source badge reads `Changed since Re-index`, `Not in the index`, or `Missing from the library`. An empty thread lists up to five `##` headings and does not send them. Library’s Ask link and heading links fill Search in and the draft. They do not send. `GET /api/docs?suggest=` returns `suggestions`. A bad `suggest` is HTTP 400. A stale index shows a note linking to Library. Dark/light choice is `localStorage` `northwind-theme`. Mark wrong appends a local miss file.
- `src/static/render.js` — one escaped Markdown renderer for Ask and Library. A mermaid fence becomes a diagram only when the caller asks. A finished answer also draws a fence the model left open. Chat excerpts draw a closed fence beside the plain text. `drawMermaid` uses `securityLevel: "strict"`, `htmlLabels: false`, and `mermaid.render`. It does not use `class="mermaid"` or `startOnLoad`.
- `src/static/vendor/mermaid.min.js` — Mermaid 11.17.2, same origin. No CDN at runtime.
- `src/static/library.html` — Library UI: review queue, editor, file list, folder pills, preview, upload, delete, Re-index. A selected folder pill stages `folder/basename`. The page button still rebuilds everything; a file row posts that one `.md`, `.pdf`, or image. Images have Preview, Ask, and Re-index file. A staged image upsert shows the picture from `GET /api/review/{path}/media`. PDFs have no editor.
- `src/static/app.css` — shared dark/light theme, header, nav
- `src/static/manifest.webmanifest` — PWA install metadata (name “Ask Northwind”, standalone, `start_url` `/`)
- `src/static/sw.js` — caches the UI shell (`ask-northwind-v31`); precaches `/`, `/library`, `/app.css`, `/render.js`, and `/vendor/mermaid.min.js`; never `/ws` or `/api/*`. Bump the cache name when the shell changes.
- `src/query_log.py` — append-only `src/data/query_log.jsonl` (gitignored, schema `"v": 2`, which adds `llm_usage`: Copilot tokens and AI credits for the answer, or null when no Copilot call ran). `server.py` `_pump` calls `log_done()` once per finished answer, passing the usage its worker collected; `generate.answer()` (CLI) logs through `log_cli_answer()` with session id `cli`; it only queues, and one daemon thread writes, so a slow or failing disk never touches the chat. Session id is the `northwind_sid` cookie. `POST /feedback` `{session_id, ts, vote}` patches that record's `feedback`; the `done` event carries `log: {session_id, ts}` for the page's thumbs. A follow-up within 10 minutes sets `prior_followup` on the later record. Plan: `docs/superpowers/plans/2026-12-10-query-logging-and-measurement.md`.
- `src/generate.py` — `answer` and `answer_stream` search the standalone question plus up to eight other wordings, fuse those lists, keep other files, and follow one wikilink hop. `cli.py` calls `answer`, so it uses that same path and does not pass history. `SYSTEM_PROMPT` forces citations, allows a value that follows from the excerpts, and otherwise requires exactly “Answer not found in the documents”. It adds one closed mermaid fence when the user asks for a diagram, and does not add one on any other question. Labels are plain text. The prompt includes today’s date. Empty history skips the follow-up rewrite. A follow-up calls `complete()` (`REWRITE_MAX_TOKENS = 80`) for one standalone question, then the expansion call (`EXPAND_MAX_TOKENS = 320`). `clean_rewrite` keeps the first line, strips one pair of wrapping quotes, and rejects empty text or anything over `RETRIEVAL_QUERY_MAX` (400). `clean_expansions` keeps at most eight lines the same way. Failure of either call falls back to the question already in hand. `normalize_history` keeps completed pairs only: at most 8 messages, 1500 characters each, 6000 characters total; a trailing user item is dropped and the oldest pairs go first. Citation numbers apply only to this turn’s excerpts.
- `src/llm.py` — vendor boundary: `complete()` / `stream()`; `LLM_PROVIDER` + `LLM_MODEL` + `LLM_BASE_URL` + `LLM_API_KEY`. `MAX_TOKENS` is 1200 so one diagram fits. The rewrite stays at 80. Format stays at 4096. For Copilot it also reads `copilot_usage` (AI credits) per call; `begin_usage_scope()` / `collect_usage()` hand the per-thread calls to the query log. Boundary exceptions for this: `server.py` opens the scope in its answer worker, and `generate.answer()` wraps the CLI path to log usage.
- `src/eval.py` — `TEST_SET` of 20 labeled queries; metric is source-doc recall@k for vector, ungated rerank, confident rerank, and hybrid; not answer correctness. On this set those are 95% / 95% / 100% / 100% at k=1, and 100% at k=3 and k=5. Vector still misses “When do I need to enroll in health insurance as a new hire?” Ungated rerank still misses “What happens if I don't return my laptop when I leave the company?” Confident misses none. Hybrid misses none. The first three columns stay on `hybrid=False`.
- `src/docs/` — 11 synthetic `.md` files; company name is Northwind

## Environment

- LLM generation (`cli.py` / `generate.py` / `server.py`): `LLM_PROVIDER` = `anthropic` \| `openai` \| `ollama` \| `xai`. Keys: `LLM_API_KEY`, or `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `XAI_API_KEY`. Unset provider + `ANTHROPIC_API_KEY` keeps the old Anthropic default. Copy `src/.env.example` → `src/.env` (gitignored; loaded by `llm.py`, `chunk.py`, `server.py`, and `auth.py`; a shell export wins). Retrieval and eval run fully offline after models are cached.
- Corpus path: `DOCS_DIR` (relative to `src/`, `~` expands, absolute allowed). Unset keeps `src/docs`. Restart and Re-index after changing. `index/` is not configurable.
- Several folders: `DOCS_DIR` may be a JSON array of folder paths, `DOCS_DIR='["/a/notes","/b/wiki"]'`. Folders only. A missing, unreadable, non-folder, or repeated entry is skipped with a `DOCS_DIR:` warning on stderr; invalid JSON loads no folder. If no entry is usable, the corpus is empty: the Library lists nothing and a build fails with `No chunks to index.` without replacing the index. With two or more distinct folders, `source_file` is `<label>/<path>`, where the label is the folder name (`-2`, `-3` when names repeat). One folder keeps plain names. Library uploads then send `docs_root=<label>` and the page shows an "Upload to folder" picker; a missing or unconfigured label is HTTP 400. Edits, deletes, reads, and Approve go to the folder named by the label.
- Web UI bind: `HOST` and `PORT` in `.env`. Unset keeps `127.0.0.1` port `8000`. `HOST=0.0.0.0` accepts other machines on the same network; they open `http://<lan-ip>:<PORT>`. `PORT` must be an integer from 1 through 65535. Restart `server.py` after changing. The port requires the master password. The cookie idle window is 10 days (`864000` seconds) and slides on use. Logout kills that one token and its open sockets. Idle expiry closes that token’s sockets too. A new login does not revoke older tokens. CLI stays unlocked. Restart after changing `LOCK_PASSWORD`. Existing rows die because the stamp no longer matches. Their sockets die because the old process exits, not because the new process sends `1008`.
- First retrieve/eval/index build downloads Hugging Face models; subsequent runs use the local cache.
- `index/`, `.venv/`, and `src/sessions.json` are gitignored. A committed tree has no index; rebuild locally. Do not commit the password.

## Coding conventions

- Flat modules, not a package. Imports are `from chunk import …` / `from retrieve import …` / `from library import …`. Run from `src/` (or put it on `PYTHONPATH`).
- Each file is both an importable module and a `__main__` CLI.
- Resolve paths from `Path(__file__).parent`, never from cwd.
- Dataclasses + modern type hints (`list[Chunk]`, `float | None`). No Pydantic.
- Module constants for tunables (`CHUNK_SIZE`, `EMBEDDING_MODEL`, `MODEL`).
- Module-level docstring explains *why* (what the naive alternative gets wrong), not just what the file does.
- Keep it framework-light. FastAPI is the existing PWA/WebSocket shell only. Do not add LangChain, Flask, extra HTML routes beyond `/library`, or extra deps unless the task needs them.
- Synthetic docs: `# Title` then `##` sections. Chunking only splits on `## ` headings.
- Do not commit uploaded probe files or `index/`.

## Testing

- No pytest. The only unit tests are `src/test_query_log.py` (query log and `/feedback`). Retrieval accuracy is `eval.py` recall@k (did the expected `source_file` appear in the top-k chunks).
- Verify library/API changes with `python -c` or FastAPI `TestClient` against `server.py`, plus `eval.py` when retrieval or `build()` changes. Do not add a test runner.
- On this corpus the four `eval.py` columns at k=1 are 95% vector, 95% ungated rerank, 100% confident, and 100% hybrid, and 100% at k=3 and k=5. Vector and ungated rerank fail *different* queries (benefits enrollment vs laptop return). The confident column is still the vector pool plus the gate. Hybrid misses none. Treat eval-set changes as the source of truth, not a single example query. Fail a retrieval change if any column’s @3 drops below 100%, or if the confident column’s @1 drops below 100%.
- `eval.py` does not call the LLM.

## Gotchas

- Rebuild the index after any corpus edit (CLI `build_index.py` or the UI **Re-index**); retrieval reads whatever is on disk. A running server does not pick up a CLI rebuild until Re-index or restart.
- Approve writes the live file. Ask can still cite the previous index until Re-index; the Ask note and the Library `changed` badge are the signal, not a rebuild. A staged upload is invisible to search until Approve and then Re-index.
- Do not treat ungated rerank as strictly better. The laptop-return query is right in vector search and wrong in rerank order (`it_security_policy.md`, logit below 0). That miss stays in the ungated column. The confident column is still the vector pool plus the gate. `eval.py` must keep printing the ungated column.
- Generation may compute a value that follows from the excerpts, including a date difference using the date in the prompt. It must not add a fact the excerpts do not contain. If they do not support an answer, the reply is `Answer not found in the documents`.
- PWA caches the shell only (`/`, `/library`, `/app.css`, `/render.js`, `/vendor/mermaid.min.js`, manifest, sw, icons). Ask, upload, and re-index still need the server. Offline Library copy is “You're offline.”; Ask still uses “Not connected. Use Reconnect.”
- Hybrid BM25 and the fused Ask pool are in. Folder upload, preview wikilinks, one-file re-index, Mermaid in previews and answers, image and PDF preview, PDF text-layer indexing, OCR of a PDF page with no text layer from its embedded images, and local OCR of image files are in (see Library and Re-index, and `docs/superpowers/specs/2026-11-03-mermaid-pdf-media-design.md` for the earlier media boundary). A page that already has text is not OCR'd. A file that still yields zero chunks is indexed and badged no text extracted. Ask searches up to eight extra wordings of any question, fuses them, prefers other files, and follows one wikilink hop. Still not built: metadata filters, RAGAS, citation verification, per-user accounts, vision captions, Word, SVG, auto-reindex, and a server-side chat log — see README. Don’t silently “upgrade” the demo into those unless asked. Multi-turn Ask is in scope: browser-local threads, a standalone search question, and the recent turns of the active thread in the answer prompt.
- `src/sessions.json` is gitignored. Do not commit the password. A copied cookie dies at logout of that token, not at the next login.
