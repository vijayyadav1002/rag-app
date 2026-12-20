"""
Append-only query log, written off the request path.

server.py builds one record per finished answer and hands it to
`log_query()`, which only puts it on a queue. generate.answer() (the CLI)
logs through `log_cli_answer()` with session id "cli". One daemon thread
owns the file, so lines never interleave and a slow disk cannot delay an
answer. A vote patches the matching line on that same thread. Every failure
here is a warning on stderr, never an exception in the chat.

Record fields: see docs/superpowers/plans/2026-12-10-query-logging-and-measurement.md.
Schema v2 adds `llm_usage`: what llm.collect_usage() returned for the answer
(Copilot calls with tokens and AI credits), or null when no Copilot call ran.
Only ids, scores, and the answer are stored, never excerpt text.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 2
LOG_PATH = Path(__file__).resolve().parent / "data" / "query_log.jsonl"
FOLLOWUP_SECONDS = 600
FEEDBACK_TOLERANCE_SECONDS = 5.0
VOTES = ("up", "down")
CLI_SESSION_ID = "cli"
_QUEUE_MAX = 10_000

_queue: queue.Queue = queue.Queue(maxsize=_QUEUE_MAX)
_thread: threading.Thread | None = None
_state_lock = threading.Lock()
_last_query: dict[str, float] = {}


def _warn(message: str) -> None:
    print(f"query log: {message}", file=sys.stderr)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _prior_followup(session_id: str, now: float) -> bool:
    """True when this session asked something in the last ten minutes."""
    with _state_lock:
        before = _last_query.get(session_id)
        _last_query[session_id] = now
        if len(_last_query) > 1000:
            for key in [k for k, seen in _last_query.items() if now - seen > FOLLOWUP_SECONDS]:
                del _last_query[key]
    return before is not None and now - before <= FOLLOWUP_SECONDS


def _passage_id(row: dict) -> str:
    name = str(row.get("source_file") or "")
    heading = str(row.get("heading") or "")
    return f"{name}#{heading}" if heading else name


def _top(rows: object, score_key: str) -> list[dict]:
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        score = row.get(score_key)
        out.append({
            "id": _passage_id(row),
            "score": float(score) if isinstance(score, (int, float)) else None,
        })
    return out


class QueryTurn:
    """Collects the events of one answer so server.py can log it once."""

    def __init__(self, question: str) -> None:
        self.question = question
        self.query = ""
        self.trace: dict = {}
        self.chunks: list = []
        self.tokens: list[str] = []

    def see(self, event: dict) -> None:
        try:
            kind = event.get("type")
            if kind == "status" and event.get("query"):
                self.query = str(event["query"])
            elif kind == "sources":
                self.trace = event.get("trace") or {}
                self.chunks = event.get("chunks") or []
            elif kind == "token":
                self.tokens.append(str(event.get("text") or ""))
        except Exception as exc:
            _warn(f"could not read event: {exc}")

    def record(self, session_id: str, llm_usage: dict | None = None) -> dict:
        now = time.time()
        trace = self.trace if isinstance(self.trace, dict) else {}
        gate = None
        if trace.get("rank_source"):
            gate = "rerank_accepted" if trace.get("trusted") else "vector_fallback"
        citations = [_passage_id(c) for c in self.chunks if isinstance(c, dict)]
        return {
            "v": SCHEMA_VERSION,
            "ts": _iso(datetime.fromtimestamp(now, timezone.utc)),
            "session_id": session_id,
            "question_raw": self.question,
            "question_rewritten": self.query or self.question,
            "retrieval": {
                "lexical_top": _top(trace.get("lexical"), "lexical_score"),
                "vector_top": _top(trace.get("vector"), "vector_score"),
                "fused_top": None,  # retrieve_explained() does not expose the fused list
                "rerank_top": _top(trace.get("rerank"), "rerank_score"),
                "gate": gate,
            },
            "answer": "".join(self.tokens),
            "citations": citations,
            "prior_followup": _prior_followup(session_id, now),
            "feedback": None,
            "llm_usage": llm_usage,
        }


def log_done(turn: QueryTurn, session_id: str, llm_usage: dict | None = None) -> dict | None:
    """Queue the record for a finished answer. Returns what the page needs to vote."""
    try:
        record = turn.record(session_id, llm_usage)
        log_query(record)
        return {"session_id": record["session_id"], "ts": record["ts"]}
    except Exception as exc:
        _warn(f"could not build record: {exc}")
        return None


def log_cli_answer(question: str, answer: str, chunks: object, llm_usage: dict | None) -> None:
    """One record for a CLI answer, written before returning. Never raises.

    The CLI has no retrieval trace, so the retrieval lists are empty.
    """
    try:
        turn = QueryTurn(question)
        turn.tokens = [answer or ""]
        turn.chunks = [
            {"source_file": getattr(c, "source_file", ""), "heading": getattr(c, "heading", "")}
            for c in (chunks if isinstance(chunks, list) else [])
        ]
        log_query(turn.record(CLI_SESSION_ID, llm_usage))
        flush()  # the process exits right after; the daemon writer must finish first
    except Exception as exc:
        _warn(f"could not log CLI answer: {exc}")


def log_query(record: dict) -> None:
    """Queue one record. Never blocks, never raises."""
    _submit(("append", record))


def log_feedback(session_id: str, ts: str, vote: str) -> None:
    """Queue a vote for the line with this session and a nearby timestamp."""
    _submit(("vote", session_id, ts, vote))


def flush() -> None:
    """Wait until everything queued so far is on disk. For tests and shutdown."""
    _queue.join()


def _submit(item: tuple) -> None:
    try:
        _ensure_thread()
        _queue.put_nowait(item)
    except Exception as exc:
        _warn(f"dropped {item[0]}: {exc}")


def _ensure_thread() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    with _state_lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_run, name="query-log", daemon=True)
            _thread.start()


def _run() -> None:
    while True:
        item = _queue.get()
        try:
            if item[0] == "append":
                _append(item[1])
            else:
                _patch(item[1], item[2], item[3])
        except Exception as exc:
            _warn(f"{item[0]} failed: {exc}")
        finally:
            _queue.task_done()


def _append(record: dict) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(line)


def _seconds(ts: object) -> float | None:
    try:
        return datetime.fromisoformat(str(ts)).timestamp()
    except ValueError:
        return None


def _patch(session_id: str, ts: str, vote: str) -> None:
    target = _seconds(ts)
    if target is None or vote not in VOTES or not LOG_PATH.exists():
        _warn("vote dropped: no matching record")
        return
    lines = LOG_PATH.read_text(encoding="utf-8").splitlines()
    best: tuple[float, int, dict] | None = None
    for index, line in enumerate(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("session_id") != session_id:
            continue
        seen = _seconds(row.get("ts"))
        if seen is None or abs(seen - target) > FEEDBACK_TOLERANCE_SECONDS:
            continue
        gap = abs(seen - target)
        if best is None or gap <= best[0]:
            best = (gap, index, row)
    if best is None:
        _warn("vote dropped: no matching record")
        return
    best[2]["feedback"] = vote
    lines[best[1]] = json.dumps(best[2], ensure_ascii=False)
    tmp = LOG_PATH.with_name(LOG_PATH.name + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, LOG_PATH)
