"""
Checks for several DOCS_DIR folders. Run from src/: python test_multi_docs.py

No pytest, no model, no index build, no API key. The heavy imports (faiss,
sentence_transformers) are stubbed. Markdown formatting is stubbed to return
its input, so staging an upload never calls a provider. Everything else is
the real chunk.py, library.py, media.py, review.py, build_index digest
helpers, and the server.py upload and Library routes.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

for _name in ("faiss", "sentence_transformers"):
    _mod = types.ModuleType(_name)
    if _name == "sentence_transformers":
        _mod.SentenceTransformer = _mod.CrossEncoder = object
    sys.modules.setdefault(_name, _mod)

import chunk  # noqa: E402
import library  # noqa: E402
import media  # noqa: E402
import review  # noqa: E402


class MultiDocsCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.review_dir = self.base / "review"
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        fmt = mock.patch.object(review.format_md, "format_markdown", side_effect=lambda text: text)
        fmt.start()
        self.addCleanup(fmt.stop)
        chunk._warned.clear()

    def folder(self, rel: str, files: dict[str, str] | None = None) -> Path:
        path = self.base / rel
        path.mkdir(parents=True, exist_ok=True)
        for name, text in (files or {}).items():
            target = path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return path

    def set_docs(self, value: str | None) -> None:
        if value is None:
            os.environ.pop("DOCS_DIR", None)
        else:
            os.environ["DOCS_DIR"] = value

    def roots(self) -> tuple[list[tuple[Path, str]], str]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            found = chunk.docs_roots()
        return found, err.getvalue()


class ParsingTests(MultiDocsCase):
    def test_unset_is_src_docs(self) -> None:
        self.set_docs(None)
        self.assertEqual(chunk.docs_roots(), [(chunk._ROOT / "docs", "")])
        self.assertEqual(chunk.resolve_docs_dir(), chunk._ROOT / "docs")

    def test_single_path_unchanged(self) -> None:
        one = self.folder("one", {"a.md": "# A\n"})
        self.set_docs(str(one))
        self.assertEqual(chunk.docs_roots(), [(one, "")])
        self.assertEqual(chunk.resolve_docs_dir(), one)
        self.assertEqual([rel for _p, rel in chunk.corpus_markdown_paths()], ["a.md"])
        self.assertFalse(chunk.multi_docs())

    def test_single_missing_path_is_kept_as_before(self) -> None:
        missing = self.base / "missing"
        self.set_docs(str(missing))
        self.assertEqual(chunk.docs_roots(), [(missing, "")])
        self.assertEqual(chunk.corpus_markdown_paths(), [])

    def test_relative_single_path_is_from_src(self) -> None:
        self.set_docs("docs")
        self.assertEqual(chunk.resolve_docs_dir(), chunk._ROOT / "docs")

    def test_json_list_of_folders(self) -> None:
        a = self.folder("alpha")
        b = self.folder("beta")
        self.set_docs(json.dumps([str(a), str(b)]))
        self.assertEqual(chunk.docs_roots(), [(a, "alpha"), (b, "beta")])
        self.assertEqual(chunk.resolve_docs_dir(), a)
        self.assertTrue(chunk.multi_docs())

    def test_json_list_with_one_folder_keeps_plain_names(self) -> None:
        a = self.folder("alpha", {"a.md": "# A\n"})
        self.set_docs(json.dumps([str(a)]))
        self.assertEqual(chunk.docs_roots(), [(a, "")])
        self.assertEqual([rel for _p, rel in chunk.corpus_markdown_paths()], ["a.md"])

    def test_invalid_json_loads_nothing_and_warns(self) -> None:
        self.set_docs('["/a", ')
        found, err = self.roots()
        self.assertEqual(found, [])
        self.assertIn("not a valid JSON array", err)
        self.assertEqual(chunk.corpus_markdown_paths(), [])
        self.assertFalse(chunk.resolve_docs_dir().is_dir())

    def test_duplicate_basenames_get_numbered_labels(self) -> None:
        a = self.folder("x/docs")
        b = self.folder("y/docs")
        c = self.folder("z/docs")
        self.set_docs(json.dumps([str(a), str(b), str(c)]))
        self.assertEqual(chunk.docs_roots(), [(a, "docs"), (b, "docs-2"), (c, "docs-3")])

    def test_same_folder_listed_twice_is_kept_once(self) -> None:
        a = self.folder("alpha", {"a.md": "# A\n"})
        self.set_docs(json.dumps([str(a), str(a) + "/"]))
        found, err = self.roots()
        self.assertEqual(found, [(a, "")])
        self.assertIn("same folder listed twice", err)

    def test_hidden_folder_label_is_a_safe_segment(self) -> None:
        a = self.folder(".vault", {"a.md": "# A\n"})
        b = self.folder("beta")
        self.set_docs(json.dumps([str(a), str(b)]))
        self.assertEqual(chunk.docs_roots(), [(a, "folder.vault"), (b, "beta")])
        self.assertEqual(library.live_path("folder.vault/a.md")[0], a / "a.md")


class SkipTests(MultiDocsCase):
    def test_missing_file_and_unreadable_entries_are_skipped(self) -> None:
        a = self.folder("alpha", {"a.md": "# A\n"})
        b = self.folder("beta", {"b.md": "# B\n"})
        note = self.folder("notes", {"n.md": "# N\n"}) / "n.md"
        locked = self.folder("locked", {"l.md": "# L\n"})
        missing = self.base / "gone"
        self.set_docs(json.dumps([str(a), str(missing), str(note), str(locked), 7, str(b)]))
        real_scandir = os.scandir

        def scandir(path):
            if Path(path) == locked:
                raise PermissionError(str(path))
            return real_scandir(path)

        with mock.patch.object(chunk.os, "scandir", side_effect=scandir):
            found, err = self.roots()
            names = [rel for _p, rel in chunk.corpus_markdown_paths()]
        self.assertEqual([root for root, _label in found], [a, b])
        self.assertIn(f"skipped {missing}: missing", err)
        self.assertIn(f"skipped {note}: not a folder", err)
        self.assertIn(f"skipped {locked}: unreadable", err)
        self.assertIn("skipped 7: not a folder path", err)
        self.assertEqual(names, ["alpha/a.md", "beta/b.md"])

    def test_labels_stay_stable_when_an_earlier_folder_is_skipped(self) -> None:
        a = self.base / "x/docs"
        b = self.folder("y/docs")
        c = self.folder("z/docs")
        self.set_docs(json.dumps([str(a), str(b), str(c)]))
        found, _err = self.roots()
        self.assertEqual(found, [(b, "docs-2"), (c, "docs-3")])

    def test_one_usable_of_two_listed_keeps_its_label(self) -> None:
        a = self.folder("alpha", {"a.md": "# A\n"})
        self.set_docs(json.dumps([str(a), str(self.base / "gone")]))
        found, _err = self.roots()
        self.assertEqual(found, [(a, "alpha")])
        self.assertEqual([rel for _p, rel in chunk.corpus_markdown_paths()], ["alpha/a.md"])

    def test_all_skipped_is_an_empty_corpus(self) -> None:
        self.set_docs(json.dumps([str(self.base / "gone"), str(self.base / "also-gone")]))
        found, err = self.roots()
        self.assertEqual(found, [])
        self.assertIn("The corpus is empty", err)
        self.assertEqual(library.list_docs(index_dir=self.base / "index"), [])
        with self.assertRaises(FileNotFoundError):
            library.read_doc("gone/a.md")
        import build_index

        with self.assertRaises(build_index.IndexBuildError):
            build_index.build(index_dir=self.base / "index")
        self.assertFalse((self.base / "index").exists())


class ListingTests(MultiDocsCase):
    def setUp(self) -> None:
        super().setUp()
        self.a = self.folder("alpha", {"same.md": "# A\n\n## Section\n\nAlpha text.\n", "sub/deep.md": "# Deep\n\n## Section\n\nDeep text.\n"})
        self.b = self.folder("beta", {"same.md": "# B\n\n## Section\n\nBeta text.\n"})
        (self.b / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        self.set_docs(json.dumps([str(self.a), str(self.b)]))
        self.index = self.base / "index"

    def test_names_are_prefixed_per_folder(self) -> None:
        names = [rel for _p, rel in chunk.corpus_markdown_paths()]
        self.assertEqual(names, ["alpha/same.md", "alpha/sub/deep.md", "beta/same.md"])
        rows = library.list_docs(index_dir=self.index)
        self.assertEqual(
            [(row["name"], row["kind"]) for row in rows],
            [("alpha/same.md", "note"), ("alpha/sub/deep.md", "note"),
             ("beta/pic.png", "image"), ("beta/same.md", "note")],
        )

    def test_nested_folder_file_is_listed_once(self) -> None:
        self.set_docs(json.dumps([str(self.a), str(self.a / "sub")]))
        names = [rel for _p, rel in chunk.corpus_markdown_paths()]
        self.assertEqual(names, ["alpha/same.md", "alpha/sub/deep.md"])

    def test_collect_corpus_uses_prefixed_names(self) -> None:
        with mock.patch.object(media, "_image_chunks", return_value=([], None)):
            corpus = media.collect_corpus(None)
        self.assertEqual({c.source_file for c in corpus.chunks},
                         {"alpha/same.md", "alpha/sub/deep.md", "beta/same.md"})
        self.assertIn("beta/pic.png", corpus.files)

    def test_collect_named_and_digest_route_by_label(self) -> None:
        named = media.collect_named(None, ("beta/same.md", "alpha/sub/deep.md", "gamma/x.md"))
        self.assertEqual(named.files, ("alpha/sub/deep.md", "beta/same.md"))
        self.assertEqual(media.corpus_file("beta/same.md", None), self.b / "same.md")
        self.assertIsNone(media.corpus_file("gamma/same.md", None))

    def test_reads_route_to_the_holding_folder(self) -> None:
        self.assertEqual(library.read_doc("beta/same.md")["body"], "# B\n\n## Section\n\nBeta text.\n")
        self.assertEqual(library.read_doc("alpha/same.md")["body"], "# A\n\n## Section\n\nAlpha text.\n")
        self.assertEqual(media.open_media("beta/pic.png").filename, "pic.png")

    def test_search_and_headings_use_prefixed_names(self) -> None:
        hits = library.search_phrases("# B")
        self.assertEqual([hit["name"] for hit in hits], ["beta/same.md"])


class PathSafetyTests(MultiDocsCase):
    def setUp(self) -> None:
        super().setUp()
        self.a = self.folder("alpha", {"a.md": "# A\n"})
        self.b = self.folder("beta", {"b.md": "# B\n"})
        self.outside = self.folder("outside", {"secret.md": "# S\n"})
        self.set_docs(json.dumps([str(self.a), str(self.b)]))

    def test_traversal_is_rejected(self) -> None:
        for name in ("alpha/../outside/secret.md", "../outside/secret.md", "/etc/passwd.md"):
            with self.assertRaises(library.UnsafeNameError):
                library.live_path(name)

    def test_symlink_escape_from_a_labeled_folder_is_rejected(self) -> None:
        (self.a / "link.md").symlink_to(self.outside / "secret.md")
        (self.a / "link.png").symlink_to(self.outside / "secret.md")
        with self.assertRaises(library.UnsafeNameError):
            library.read_doc("alpha/link.md")
        with self.assertRaises(media.MediaPathError):
            media.open_media("alpha/link.png")

    def test_unknown_label_is_not_found(self) -> None:
        with self.assertRaises(FileNotFoundError):
            library.read_doc("gamma/a.md")
        with self.assertRaises(FileNotFoundError):
            library.read_doc("a.md")
        with self.assertRaises(FileNotFoundError):
            library.delete_doc("outside/secret.md")
        self.assertTrue((self.outside / "secret.md").is_file())

    def test_explicit_docs_dir_argument_stays_single_folder(self) -> None:
        path, rel = library.live_path("secret.md", self.outside)
        self.assertEqual((path, rel), (self.outside / "secret.md", "secret.md"))


class EditDeleteTests(MultiDocsCase):
    def setUp(self) -> None:
        super().setUp()
        self.a = self.folder("alpha", {"same.md": "# A\n"})
        self.b = self.folder("beta", {"same.md": "# B\n", "pic.png": "png"})
        self.set_docs(json.dumps([str(self.a), str(self.b)]))

    def test_edit_writes_the_holding_folder(self) -> None:
        proposal = review.save_draft("beta/same.md", "# B2\n", review_dir=self.review_dir)
        self.assertEqual(proposal.target, "beta/same.md")
        review.approve("beta/same.md", review_dir=self.review_dir)
        self.assertEqual((self.b / "same.md").read_text(), "# B2\n")
        self.assertEqual((self.a / "same.md").read_text(), "# A\n")

    def test_write_doc_routes_by_label(self) -> None:
        library.write_doc("alpha/same.md", b"# A2\n")
        self.assertEqual((self.a / "same.md").read_text(), "# A2\n")
        self.assertEqual((self.b / "same.md").read_text(), "# B\n")

    def test_delete_removes_from_the_holding_folder(self) -> None:
        review.stage_delete("beta/same.md", review_dir=self.review_dir)
        review.approve("beta/same.md", review_dir=self.review_dir)
        self.assertFalse((self.b / "same.md").exists())
        self.assertTrue((self.a / "same.md").is_file())

    def test_media_delete_removes_from_the_holding_folder(self) -> None:
        stage = self.base / "stage"
        media.stage_delete("beta/pic.png", stage_dir=stage)
        media.approve_media("beta/pic.png", stage_dir=stage)
        self.assertFalse((self.b / "pic.png").exists())

    def test_direct_delete_routes_by_label(self) -> None:
        library.delete_doc("alpha/same.md")
        self.assertFalse((self.a / "same.md").exists())
        self.assertTrue((self.b / "same.md").is_file())


class UploadTests(MultiDocsCase):
    def setUp(self) -> None:
        super().setUp()
        self.a = self.folder("alpha", {"a.md": "# A\n"})
        self.b = self.folder("beta")
        self.set_docs(json.dumps([str(self.a), str(self.b)]))

    def test_upload_to_chosen_folder(self) -> None:
        target = library.upload_target("beta")
        proposal = review.stage_upload(
            "new.md", b"# New\n", review_dir=self.review_dir, docs_root=target
        )
        self.assertEqual(proposal.target, "beta/new.md")
        review.approve("beta/new.md", review_dir=self.review_dir)
        self.assertEqual((self.b / "new.md").read_text(), "# New\n")
        self.assertFalse((self.a / "new.md").exists())

    def test_upload_into_subfolder_of_chosen_folder(self) -> None:
        proposal = review.stage_upload(
            "new.md", b"# New\n", review_dir=self.review_dir, folder="hr", docs_root="alpha"
        )
        self.assertEqual(proposal.target, "alpha/hr/new.md")

    def test_media_upload_to_chosen_folder(self) -> None:
        stage = self.base / "stage"
        staged = media.stage_media("pic.png", b"\x89PNG", stage_dir=stage, docs_root="beta")
        self.assertEqual(staged.rel, "beta/pic.png")
        media.approve_media("beta/pic.png", stage_dir=stage)
        self.assertTrue((self.b / "pic.png").is_file())

    def test_rejects_missing_or_unconfigured_folder(self) -> None:
        with self.assertRaises(library.UploadError):
            library.upload_target("")
        with self.assertRaises(library.UploadError):
            library.upload_target("gamma")
        with self.assertRaises(library.UploadError):
            library.upload_target(str(self.b))

    def test_single_folder_ignores_target(self) -> None:
        self.set_docs(str(self.a))
        self.assertEqual(library.upload_target(""), "")
        self.assertEqual(library.upload_target("anything"), "")
        self.assertEqual(library.upload_roots(), [])
        proposal = review.stage_upload("new.md", b"# New\n", review_dir=self.review_dir)
        self.assertEqual(proposal.target, "new.md")


class ApiTests(MultiDocsCase):
    @classmethod
    def setUpClass(cls) -> None:
        from fastapi.testclient import TestClient

        import server
        from auth import TouchResult

        cls.server = server
        server.touch = lambda token, now=None: TouchResult("ok", 0)
        cls.TestClient = TestClient

    def setUp(self) -> None:
        super().setUp()
        self.a = self.folder("alpha", {"a.md": "# A\n"})
        self.b = self.folder("beta")
        for patcher in (
            mock.patch.object(review, "REVIEW_DIR", self.review_dir),
            mock.patch.object(media, "STAGE_DIR", self.base / "stage"),
            mock.patch.object(self.server, "_unlocked", lambda: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def client(self):
        client = self.TestClient(self.server.app)
        return client

    def upload(self, client, **data):
        return client.post(
            "/api/docs",
            files=[("files", ("new.md", b"# New\n", "text/markdown"))],
            data=data,
        )

    def test_multi_folder_upload_api(self) -> None:
        self.set_docs(json.dumps([str(self.a), str(self.b)]))
        client = self.client()
        body = client.get("/api/docs").json()
        self.assertEqual([row["label"] for row in body["roots"]], ["alpha", "beta"])

        res = self.upload(client, docs_root="beta")
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIn("beta/new.md", [p["target"] for p in res.json()["proposals"]])

        res = self.upload(client, docs_root="gamma")
        self.assertEqual(res.status_code, 400)
        self.assertIn("not a configured", res.json()["detail"])

        res = self.upload(client)
        self.assertEqual(res.status_code, 400)
        self.assertIn("Choose a target folder", res.json()["detail"])

        res = client.get("/api/docs/beta/a.md")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(client.get("/api/docs/alpha/a.md").status_code, 200)

    def test_single_folder_api_unchanged(self) -> None:
        self.set_docs(str(self.a))
        client = self.client()
        self.assertNotIn("roots", client.get("/api/docs").json())
        res = self.upload(client)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIn("new.md", [p["target"] for p in res.json()["proposals"]])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class UploadRootUiTests(MultiDocsCase):
    """Run the page's uploadRoot() from library.html under node."""

    def upload_root(self, roots: list[dict], selected: str = "") -> str | None:
        html = (Path(__file__).parent / "static" / "library.html").read_text(encoding="utf-8")
        start = html.index("    function uploadRoot() {")
        end = html.index("\n    }\n", start) + len("\n    }")
        script = "\n".join([
            "let roots = " + json.dumps(roots) + ";",
            "const docsRoot = {value: " + json.dumps(selected) + "};",
            html[start:end],
            "const result = uploadRoot();",
            "console.log(JSON.stringify(result === undefined ? null : result));",
        ])
        out = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
        return json.loads(out.stdout)

    def test_single_folder_mode_sends_no_label(self) -> None:
        self.assertEqual(self.upload_root([]), "")

    def test_one_usable_labeled_folder_sends_its_label(self) -> None:
        self.folder("alpha")
        self.set_docs(json.dumps([str(self.base / "alpha"), str(self.base / "gone")]))
        roots = library.upload_roots()
        self.assertEqual([row["label"] for row in roots], ["alpha"])
        self.assertEqual(self.upload_root(roots), "alpha")
        self.assertEqual(library.upload_target(self.upload_root(roots)), "alpha")

    def test_several_usable_folders_need_a_choice(self) -> None:
        roots = [{"label": "alpha", "path": "/x/alpha"}, {"label": "beta", "path": "/x/beta"}]
        self.assertIsNone(self.upload_root(roots))
        self.assertEqual(self.upload_root(roots, "beta"), "beta")


if __name__ == "__main__":
    unittest.main()
