"""
Checks for the query log and /feedback. Run from src/: python test_query_log.py

No pytest, no model, no index, no API key. The heavy imports (faiss,
sentence_transformers) are stubbed, login is stubbed, and answer_stream is a
fake that yields the same event shapes generate.py does. Everything else is
the real server.py /ws path, query_log.py writer, and /feedback endpoint.
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

for _name in ("faiss", "sentence_transformers"):
    _mod = types.ModuleType(_name)
    if _name == "sentence_transformers":
        _mod.SentenceTransformer = _mod.CrossEncoder = object
    sys.modules.setdefault(_name, _mod)

from fastapi.testclient import TestClient  # noqa: E402

import query_log  # noqa: E402
import server  # noqa: E402
from auth import TouchResult  # noqa: E402

SID = server.SID_COOKIE
P95_BUDGET_MS = 5.0


def fake_answer_stream(question, top_k=4, cancel=None, history=None, scope=None):
    yield {"type": "status", "stage": "retrieving"}
    yield {
        "type": "sources",
        "ranking": "rerank",
        "scope": "",
        "trace": {
            "best_logit": 2.5,
            "trusted": True,
            "rank_source": "rerank",
            "vector": [{"source_file": "pto.md", "heading": "Accrual", "vector_score": 0.8}],
            "rerank": [{"source_file": "pto.md", "heading": "Accrual", "rerank_score": 2.5}],
            "lexical": [{"source_file": "pto.md", "heading": "Accrual", "lexical_score": 3.1}],
        },
        "chunks": [{"n": 1, "source_file": "pto.md", "heading": "Accrual", "text": "SECRET EXCERPT"}],
    }
    yield {"type": "token", "text": "15 days "}
    yield {"type": "token", "text": f"[1] for {question}"}
    yield {"type": "done", "question": question}


def ask(client: TestClient, question: str) -> dict:
    """One /ws turn. Returns the done event."""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"question": question})
        return read_until_done(ws)


def read_until_done(ws) -> dict:
    while True:
        event = ws.receive_json()
        if event["type"] in ("done", "error"):
            return event


class QueryLogCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "query_log.jsonl"
        self.saved = (query_log.LOG_PATH, server.answer_stream, server.touch, server.log_done)
        query_log.LOG_PATH = self.path
        query_log._last_query.clear()
        server.answer_stream = fake_answer_stream
        server.touch = lambda token, now=None: TouchResult("ok", int(time.time()))
        self.addCleanup(self.restore)

    def restore(self) -> None:
        query_log.flush()
        query_log.LOG_PATH, server.answer_stream, server.touch, server.log_done = self.saved

    def client(self, sid: str = "sid-a") -> TestClient:
        client = TestClient(server.app)
        client.cookies.set(SID, sid)
        client.cookies.set("northwind_session", "x")
        return client

    def rows(self) -> list[dict]:
        query_log.flush()
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]

    def test_one_record_with_schema(self) -> None:
        event = ask(self.client(), "How many PTO days?")
        (row,) = self.rows()
        self.assertEqual(row["v"], 2)
        self.assertEqual(row["session_id"], "sid-a")
        self.assertEqual(row["question_raw"], "How many PTO days?")
        self.assertEqual(row["answer"], "15 days [1] for How many PTO days?")
        self.assertEqual(row["citations"], ["pto.md#Accrual"])
        self.assertEqual(row["retrieval"]["gate"], "rerank_accepted")
        self.assertEqual(row["retrieval"]["rerank_top"], [{"id": "pto.md#Accrual", "score": 2.5}])
        self.assertIsNone(row["feedback"])
        self.assertFalse(row["prior_followup"])
        self.assertIsNone(row["llm_usage"])  # the fake answer makes no Copilot call
        self.assertNotIn("SECRET EXCERPT", json.dumps(row))
        self.assertEqual(event["log"], {"session_id": "sid-a", "ts": row["ts"]})

    def test_llm_usage_collected_by_the_worker_is_logged(self) -> None:
        usage = {
            "provider": "copilot",
            "calls": [{"kind": "complete", "model": "gpt-6-luna", "outcome": "ok",
                       "nano_aiu": 4285520000, "credits": 4.28552, "credits_source": "reported"},
                      {"kind": "stream", "model": "gpt-6-luna", "outcome": "ok",
                       "nano_aiu": None, "credits": None, "credits_source": "missing"}],
            "credits_total": 4.28552,
            "credits_missing": 1,
        }
        original = server.collect_usage
        server.collect_usage = lambda: json.loads(json.dumps(usage))
        self.addCleanup(setattr, server, "collect_usage", original)
        ask(self.client(), "How many PTO days?")
        (row,) = self.rows()
        self.assertEqual(row["llm_usage"], usage)

    def test_llm_usage_is_null_when_no_copilot_call_ran(self) -> None:
        ask(self.client(), "How many PTO days?")
        (row,) = self.rows()
        self.assertIn("llm_usage", row)
        self.assertIsNone(row["llm_usage"])

    def test_cli_answer_is_logged_with_session_cli(self) -> None:
        chunk = types.SimpleNamespace(source_file="pto.md", heading="Accrual")
        query_log.log_cli_answer("How many PTO days?", "15 days", [chunk], None)
        (row,) = self.rows()
        self.assertEqual((row["v"], row["session_id"]), (2, "cli"))
        self.assertEqual(row["answer"], "15 days")
        self.assertEqual(row["citations"], ["pto.md#Accrual"])
        self.assertIsNone(row["llm_usage"])

    def test_followup_flag_is_on_the_later_record(self) -> None:
        client = self.client()
        ask(client, "first")
        ask(client, "second")
        ask(self.client("sid-b"), "other session")
        flags = [row["prior_followup"] for row in self.rows()]
        self.assertEqual(flags, [False, True, False])

    def test_cookie_is_issued_on_first_page_load(self) -> None:
        client = TestClient(server.app)
        response = client.get("/")
        self.assertIn(SID, response.cookies)

    def test_twenty_parallel_asks_make_twenty_clean_lines(self) -> None:
        def one(n: int) -> None:
            ask(self.client(f"sid-{n}"), f"question {n} " + "x" * 2000)

        with ThreadPoolExecutor(max_workers=20) as pool:
            list(pool.map(one, range(20)))
        rows = self.rows()  # json.loads on every line: an interleaved line would raise
        self.assertEqual(len(rows), 20)
        self.assertEqual({row["session_id"] for row in rows}, {f"sid-{n}" for n in range(20)})
        for row in rows:
            self.assertEqual(row["v"], 2)
            self.assertTrue(row["question_raw"].startswith("question "))

    def test_unwritable_log_path_still_answers(self) -> None:
        blocker = Path(self.tmp.name) / "blocker"
        blocker.write_text("a file, so mkdir under it fails")
        query_log.LOG_PATH = blocker / "query_log.jsonl"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            event = ask(self.client(), "still works?")
            query_log.flush()
        self.assertEqual(event["type"], "done")
        self.assertIn("query log: append failed", err.getvalue())

    def test_writer_that_throws_still_answers(self) -> None:
        def boom(record):
            raise RuntimeError("disk on fire")

        original = query_log._append
        query_log._append = boom
        self.addCleanup(setattr, query_log, "_append", original)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            event = ask(self.client(), "still works?")
            query_log.flush()
        self.assertEqual(event["type"], "done")
        self.assertIn("disk on fire", err.getvalue())

    def test_queueing_failure_still_answers(self) -> None:
        def boom(record):
            raise RuntimeError("queue gone")

        original = query_log.log_query
        query_log.log_query = boom
        self.addCleanup(setattr, query_log, "log_query", original)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            event = ask(self.client(), "still works?")
        self.assertEqual(event["type"], "done")
        self.assertIn("queue gone", err.getvalue())

    def test_feedback_patches_the_matching_record(self) -> None:
        client = self.client()
        first = ask(client, "one")["log"]
        time.sleep(0.02)
        second = ask(client, "two")["log"]
        response = client.post("/feedback", json={**second, "vote": "down"})
        self.assertEqual(response.status_code, 204)
        rows = self.rows()
        self.assertEqual([row["feedback"] for row in rows], [None, "down"])
        client.post("/feedback", json={**first, "vote": "up"})
        self.assertEqual([row["feedback"] for row in self.rows()], ["up", "down"])

    def test_unmatched_vote_is_dropped_without_error(self) -> None:
        client = self.client()
        log = ask(client, "one")["log"]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            far = client.post("/feedback", json={"session_id": "sid-a", "ts": "2001-01-01T00:00:00Z", "vote": "up"})
            wrong = client.post("/feedback", json={"session_id": "nobody", "ts": log["ts"], "vote": "up"})
            query_log.flush()
        self.assertEqual((far.status_code, wrong.status_code), (204, 204))
        self.assertEqual(err.getvalue().count("vote dropped"), 2)
        self.assertIsNone(self.rows()[0]["feedback"])

    def test_bad_vote_is_rejected(self) -> None:
        response = self.client().post("/feedback", json={"session_id": "s", "ts": "t", "vote": "sideways"})
        self.assertEqual(response.status_code, 400)

    def test_page_posts_thumbs_to_feedback(self) -> None:
        html = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('fetch("/feedback"', html)
        self.assertIn('["up",', html)
        self.assertIn('["down",', html)

    def test_log_is_gitignored(self) -> None:
        repo = Path(__file__).resolve().parent.parent
        result = subprocess.run(
            ["git", "check-ignore", "-q", "src/data/query_log.jsonl"], cwd=repo
        )
        self.assertEqual(result.returncode, 0)

    def test_p95_latency_impact_under_5ms(self) -> None:
        """Same /ws round trip with the hook on and off, interleaved in blocks."""
        client = self.client()
        real_hook = server.log_done
        times = {"on": [], "off": []}
        with client.websocket_connect("/ws") as ws:
            for _ in range(20):  # warm up
                ws.send_json({"question": "warm"})
                read_until_done(ws)
            for block in range(20):
                for mode in ("on", "off") if block % 2 == 0 else ("off", "on"):
                    server.log_done = real_hook if mode == "on" else (lambda turn, sid, llm_usage=None: None)
                    for n in range(25):
                        start = time.perf_counter()
                        ws.send_json({"question": f"q {block} {n}"})
                        read_until_done(ws)
                        times[mode].append((time.perf_counter() - start) * 1000)
        server.log_done = real_hook

        def p95(values: list[float]) -> float:
            ordered = sorted(values)
            return ordered[int(len(ordered) * 0.95) - 1]

        on, off = p95(times["on"]), p95(times["off"])
        print(f"\n  p95 with logging {on:.2f} ms, without {off:.2f} ms, impact {on - off:+.2f} ms "
              f"({len(times['on'])} asks each)", file=sys.__stderr__)
        self.assertLess(on - off, P95_BUDGET_MS)

        # The hook alone, off the socket: the cost the request thread pays.
        turn = query_log.QueryTurn("q")
        for event in fake_answer_stream("q"):
            turn.see(event)
        cost = []
        for _ in range(2000):
            start = time.perf_counter()
            query_log.log_done(turn, "sid-cost")
            cost.append((time.perf_counter() - start) * 1000)
        print(f"  hook alone p95 {p95(cost):.3f} ms", file=sys.__stderr__)
        self.assertLess(p95(cost), P95_BUDGET_MS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
