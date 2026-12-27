"""Selection helpers for Ask. No model, index, or API key.

Equal-weight fusion, the link cap, and heading collapse are pure list
work. assemble_passages is driven with fakes so a cancel or a small
limit does not load the embedder.
"""

import io
import threading
import unittest
from contextlib import redirect_stderr
from unittest import mock

import generate
import retrieve
from llm import LLMConfigError, LLMRateLimitError
from retrieve import (
    RetrievedChunk,
    assemble_passages,
    distinct_passages,
    diverse_passages,
    fuse_many,
    reserve_original,
)


def chunk(cid: str, source: str, heading: str, vector: float = 0.0, text: str = "") -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=cid,
        source_file=source,
        text=text or cid,
        vector_score=vector,
        heading=heading,
    )


class FusionTests(unittest.TestCase):
    def test_original_top_hit_keeps_a_slot(self) -> None:
        orig = chunk("orig", "q.md", "Question", 0.5)
        agreed = [chunk(f"p{i}", f"o{i}.md", f"H{i}", 0.4) for i in range(6)]
        lists = [[orig]]
        lists.extend([list(agreed) for _ in range(6)])
        fused = fuse_many(lists, 20)
        self.assertEqual([item.chunk_id for item in fused[:6]], [f"p{i}" for i in range(6)])
        self.assertEqual(fused[6].chunk_id, "orig")
        chosen = diverse_passages(distinct_passages(fused, 20), limit=6, per_file=2)
        self.assertNotIn("orig", [item.chunk_id for item in chosen])
        pinned = reserve_original(chosen, orig, 6)
        self.assertEqual(len(pinned), 6)
        self.assertEqual(pinned[-1].chunk_id, "orig")

    def test_same_heading_keeps_the_earlier_window(self) -> None:
        first = chunk("a", "f.md", "H", 0.9)
        second = chunk("b", "f.md", "H", 0.1)
        fused = fuse_many([[first], [second]], 20)
        collapsed = distinct_passages(fused, 20)
        self.assertEqual([item.chunk_id for item in collapsed], ["a"])


class LinkTests(unittest.TestCase):
    def test_later_link_can_outrank_the_first_four(self) -> None:
        source = chunk(
            "s",
            "src.md",
            "H",
            text="[[n1]] [[n2]] [[n3]] [[n4]] [[salary]]",
        )
        names = ["n1.md", "n2.md", "n3.md", "n4.md", "salary.md"]
        scores = {"n1.md": 0.1, "n2.md": 0.2, "n3.md": 0.3, "n4.md": 0.0, "salary.md": 5.0}

        def files(path: str) -> list[RetrievedChunk]:
            return [chunk(path, path, "H", text=path)]

        def fake_rerank(query: str, candidates: list[RetrievedChunk]) -> list[RetrievedChunk]:
            for item in candidates:
                item.rerank_score = scores[item.source_file]
            return sorted(candidates, key=lambda item: item.rerank_score or 0, reverse=True)

        with (
            mock.patch.object(retrieve, "_indexed_names", return_value=names),
            mock.patch.object(retrieve, "_file_chunks", side_effect=files),
            mock.patch.object(retrieve, "rerank", side_effect=fake_rerank),
        ):
            extra = retrieve.linked_passages("question", [source], limit=4)
        ids = [item.source_file for item in extra]
        self.assertIn("salary.md", ids)
        self.assertLessEqual(len(ids), 4)
        self.assertNotEqual(ids, ["n1.md", "n2.md", "n3.md", "n4.md"])
        self.assertNotIn("n4.md", ids)


class ModelCallTests(unittest.TestCase):
    def test_expand_propagates_rate_limit_and_config(self) -> None:
        for exc in (LLMRateLimitError("limited"), LLMConfigError("missing")):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch("generate.complete", side_effect=exc):
                    with self.assertRaises(type(exc)):
                        generate.expand_queries("how much pto")

    def test_expand_logs_other_failures(self) -> None:
        err = io.StringIO()
        with mock.patch("generate.complete", side_effect=RuntimeError("boom")):
            with redirect_stderr(err):
                self.assertEqual(generate.expand_queries("how much pto"), [])
        self.assertIn("Query expansion failed: boom", err.getvalue())

    def test_rewrite_propagates_rate_limit_and_config(self) -> None:
        history = [
            {"role": "user", "content": "pto policy"},
            {"role": "assistant", "content": "15 days"},
        ]
        for exc in (LLMRateLimitError("limited"), LLMConfigError("missing")):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch("generate.complete", side_effect=exc):
                    with self.assertRaises(type(exc)):
                        generate.retrieval_query("and contractors?", history)

    def test_rewrite_logs_other_failures(self) -> None:
        history = [
            {"role": "user", "content": "pto policy"},
            {"role": "assistant", "content": "15 days"},
        ]
        err = io.StringIO()
        with mock.patch("generate.complete", side_effect=RuntimeError("down")):
            with redirect_stderr(err):
                got = generate.retrieval_query("and contractors?", history)
        self.assertIn("contractors", got)
        self.assertIn("Follow-up rewrite failed: down", err.getvalue())


class AssembleTests(unittest.TestCase):
    def test_limit_is_the_passage_cap(self) -> None:
        rows = [chunk(f"c{i}", f"f{i}.md", "H", 1 - i * 0.01) for i in range(5)]

        def fake_hybrid(query: str, candidate_pool: int = 20, scope: str | None = None):
            return rows, rows, []

        def fake_rerank(query: str, candidates: list[RetrievedChunk]) -> list[RetrievedChunk]:
            for index, item in enumerate(candidates):
                item.rerank_score = float(len(candidates) - index)
            return list(candidates)

        with (
            mock.patch.object(retrieve, "hybrid_candidates", side_effect=fake_hybrid),
            mock.patch.object(retrieve, "rerank", side_effect=fake_rerank),
            mock.patch.object(retrieve, "linked_passages", return_value=[]),
        ):
            chosen, _trace = assemble_passages("q", [], limit=2)
        self.assertEqual(len(chosen), 2)

    def test_cancel_stops_before_the_next_search(self) -> None:
        cancel = threading.Event()
        calls: list[str] = []

        def fake_hybrid(query: str, candidate_pool: int = 20, scope: str | None = None):
            calls.append(query)
            cancel.set()
            return [chunk("a", "a.md", "H")], [], []

        with mock.patch.object(retrieve, "hybrid_candidates", side_effect=fake_hybrid):
            chosen, _trace = assemble_passages("q", ["other"], cancel=cancel)
        self.assertEqual(calls, ["q"])
        self.assertEqual(chosen, [])


if __name__ == "__main__":
    unittest.main()
