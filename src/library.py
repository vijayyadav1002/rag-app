"""Operate the corpus folder for the PWA library.

A multipart `folder` prefixes the basename. A missing folder still writes
the root. Upload accepts basenames only (no slashes). Delete and list use
posix-relative paths so nested files already on disk can be shown and
removed. The chunker reads markdown. PDF text and image text are read by media.py.
Upload and delete only touch
files on disk. They do not rebuild FAISS — search still reads index/
until someone calls build() + reload(). List marks an indexed file
`changed` when its bytes differ from the digest stored at index time. An
older index with no digests still falls back to mtime, because a cloud
sync can touch a timestamp without changing the text.
"""
from __future__ import annotations

import hashlib
import json
import pickle
from datetime import datetime, timezone
from pathlib import Path

from chunk import (
    corpus_markdown_paths,
    docs_roots,
    multi_docs,
    resolve_docs_dir,
    split_corpus_name,
)

DOCS_DIR = resolve_docs_dir()
INDEX_DIR = Path(__file__).parent / "index"
MAX_UPLOAD_BYTES = 1_000_000
MAX_UPLOAD_FILES = 20
# (resolved pickle path, mtime_ns, counts). A failed read is not cached.
_chunk_count_cache: tuple[str, int, dict[str, int]] | None = None


class UnsafeNameError(ValueError):
    pass


class UploadError(ValueError):
    pass


def safe_md_name(name: str) -> str:
    if not name or "\x00" in name or "/" in name or "\\" in name:
        raise UnsafeNameError("Unsafe filename.")
    base = Path(name).name
    if base != name or base in (".", "..") or base.startswith("."):
        raise UnsafeNameError("Unsafe filename.")
    if not base.lower().endswith(".md") or len(base) < 4:
        raise UnsafeNameError("Only .md filenames are allowed.")
    return base


def safe_md_relpath(name: str) -> str:
    """Relative corpus path for delete/list identity. Rejects traversal."""
    if not name or "\x00" in name or "\\" in name:
        raise UnsafeNameError("Unsafe filename.")
    path = Path(name)
    if path.is_absolute() or path.anchor:
        raise UnsafeNameError("Unsafe filename.")
    parts = path.parts
    if not parts or any(part in (".", "..") or part.startswith(".") for part in parts):
        raise UnsafeNameError("Unsafe filename.")
    if not path.name.lower().endswith(".md") or len(path.name) < 4:
        raise UnsafeNameError("Only .md filenames are allowed.")
    return path.as_posix()


def safe_folder(name: str) -> str:
    """Folder prefix joined in front of an upload basename.

    A slash stays out of the filename. Hidden segments and `..` would hide
    a note or leave the corpus, so those prefixes are refused.
    """
    raw = name.strip()
    if not raw or "\x00" in raw or "\\" in raw:
        raise UnsafeNameError("Unsafe folder.")
    path = Path(raw)
    if path.is_absolute() or path.anchor:
        raise UnsafeNameError("Unsafe folder.")
    parts = path.parts
    if not parts or any(part in (".", "..") or part.startswith(".") for part in parts):
        raise UnsafeNameError("Unsafe folder.")
    return path.as_posix()


def resolve_wikilink(target: str, names: list[str]) -> str | None:
    """Map a wikilink target onto one loaded note.

    The exact relative path wins before a filename stem. Two files named
    `notes.md` therefore do not make bare `notes` a link. Hidden segments
    and `..` stay unresolved so a target cannot point outside the list.
    """
    if not isinstance(target, str):
        return None
    raw = target.split("|", 1)[0]
    raw = raw.split("#", 1)[0].strip()
    if not raw or "\x00" in raw or "\\" in raw:
        return None
    path = Path(raw)
    if path.is_absolute() or path.anchor:
        return None
    parts = path.parts
    if not parts or any(part in (".", "..") or part.startswith(".") for part in parts):
        return None
    want = path.as_posix()
    lowered = {name.lower(): name for name in names}
    exact = lowered.get(want.lower()) or lowered.get((want if want.lower().endswith(".md") else want + ".md").lower())
    if exact:
        return exact
    stem = Path(want).stem.lower()
    stems = [name for name in names if Path(name).stem.lower() == stem]
    if len(stems) == 1:
        return stems[0]
    return None


def file_digest(path: Path) -> str:
    """SHA-256 of the file bytes. Used to tell an edit from a timestamp touch."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def clean_scope(value: object) -> str:
    """Folder or file path a question is allowed to search.

    Retrieval treats markdown, PDF, and image suffixes as one file. Anything
    else is a folder prefix. Hidden parts and traversal are rejected so a
    socket payload cannot escape the corpus.
    """
    if not isinstance(value, str):
        raise UnsafeNameError("Choose a folder or a file.")
    raw = value.strip()
    if not raw or "\x00" in raw or "\\" in raw:
        raise UnsafeNameError("Choose a folder or a file.")
    path = Path(raw)
    if path.is_absolute() or path.anchor or not path.parts:
        raise UnsafeNameError("Choose a folder or a file.")
    if any(part in (".", "..") or part.startswith(".") for part in path.parts):
        raise UnsafeNameError("Choose a folder or a file.")
    return path.as_posix()


def index_meta(index_dir: Path | None = None) -> dict:
    index_dir = index_dir or INDEX_DIR
    path = index_dir / "config.json"
    if not path.exists():
        return {"indexed_at": None, "num_chunks": None, "files": [], "digests": {}, "warnings": {}}
    with open(path) as f:
        cfg = json.load(f)
    files = cfg.get("files") or []
    if not isinstance(files, list):
        files = []
    raw = cfg.get("digests") or {}
    digests: dict[str, str] = {}
    if isinstance(raw, dict):
        for key, digest in raw.items():
            if isinstance(key, str) and isinstance(digest, str) and len(digest) == 64:
                digests[key] = digest
    raw_warnings = cfg.get("warnings") or {}
    warnings: dict[str, str] = {}
    if isinstance(raw_warnings, dict):
        for key, message in raw_warnings.items():
            if isinstance(key, str) and isinstance(message, str) and message:
                warnings[key] = message
    return {
        "indexed_at": cfg.get("indexed_at"),
        "num_chunks": cfg.get("num_chunks"),
        "files": [str(x) for x in files],
        "digests": digests,
        "warnings": warnings,
    }


def _parse_time(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def chunk_counts(index_dir: Path | None = None) -> dict[str, int] | None:
    """How many indexed windows each source file has.

    The library page shows that count beside the file. Reading the pickle on
    every refresh would redo the same work for a large vault, so the result
    is kept until `metadata.pkl` changes. Missing or unreadable metadata
    returns None — the row then omits the count instead of showing a zero
    that might mean "not chunked."
    """
    global _chunk_count_cache
    index_dir = index_dir or INDEX_DIR
    path = index_dir / "metadata.pkl"
    if not path.is_file():
        return None
    try:
        stamp = path.stat().st_mtime_ns
        key = str(path.resolve())
    except OSError:
        return None
    if (
        _chunk_count_cache
        and _chunk_count_cache[0] == key
        and _chunk_count_cache[1] == stamp
    ):
        return _chunk_count_cache[2]
    try:
        with open(path, "rb") as handle:
            chunks = pickle.load(handle)
    except (OSError, pickle.UnpicklingError, EOFError, AttributeError, ImportError, ModuleNotFoundError):
        return None
    if not isinstance(chunks, list):
        return None
    counts: dict[str, int] = {}
    for chunk in chunks:
        name = getattr(chunk, "source_file", None)
        if isinstance(name, str) and name:
            counts[name] = counts.get(name, 0) + 1
    _chunk_count_cache = (key, stamp, counts)
    return counts


def _row_kind(name: str, kinds: dict[str, str]) -> str:
    if name in kinds:
        return kinds[name]
    lower = name.lower()
    if lower.endswith(".pdf"):
        return "pdf"
    if lower.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp")):
        return "image"
    return "note"


def list_docs(docs_dir: Path | None = None, index_dir: Path | None = None) -> list[dict]:
    from media import corpus_media_paths

    meta = index_meta(index_dir)
    counts = chunk_counts(index_dir)
    indexed = set(meta["files"])
    indexed_at = _parse_time(meta.get("indexed_at"))
    digests = meta.get("digests") or {}
    warnings = meta.get("warnings") or {}
    disk = {}
    kinds: dict[str, str] = {}
    for path, rel in corpus_markdown_paths(docs_dir):
        st = path.stat()
        disk[rel] = {
            "name": rel,
            "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            "path": path,
        }
        kinds[rel] = "note"
    for item in corpus_media_paths(docs_dir):
        st = item.path.stat()
        disk[item.rel] = {
            "name": item.rel,
            "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            "path": item.path,
        }
        kinds[item.rel] = item.kind
    names = sorted(set(disk) | indexed)
    rows = []
    for name in names:
        kind = _row_kind(name, kinds)
        warning = warnings.get(name) if isinstance(warnings, dict) else None
        if name in disk:
            state = "indexed" if name in indexed else "not_indexed"
            recorded = digests.get(name)
            if state == "indexed" and recorded:
                try:
                    current = file_digest(disk[name]["path"])
                except OSError:
                    current = ""
                if current != recorded:
                    state = "changed"
            elif state == "indexed":
                mtime = _parse_time(disk[name]["mtime"])
                if indexed_at is not None and mtime is not None and mtime > indexed_at:
                    state = "changed"
            row = {key: value for key, value in disk[name].items() if key != "path"}
            row = {**row, "state": state, "chunk_count": _chunk_count(counts, name), "kind": kind}
        else:
            row = {
                "name": name,
                "size": 0,
                "mtime": None,
                "state": "missing_on_disk",
                "chunk_count": _chunk_count(counts, name),
                "kind": kind,
            }
        if isinstance(warning, str) and warning:
            row["warning"] = warning
        rows.append(row)
    return rows


def _chunk_count(counts: dict[str, int] | None, name: str) -> int | None:
    if counts is None:
        return None
    return counts.get(name, 0)


def empty_indexed_rows(docs_dir: Path | None = None, index_dir: Path | None = None) -> list[dict]:
    """Name indexed files that produced no text, without hashing them.

    list_docs() reads every indexed file to tell a later edit from the
    indexed copy. A weak answer only needs the zero-chunk names, and
    hashing the vault on that path is the slow part. Missing chunk
    counts mean the zero is unknown, so this returns nothing rather
    than calling every file empty.
    """
    counts = chunk_counts(index_dir)
    if counts is None:
        return []
    rows: list[dict] = []
    for name in index_meta(index_dir)["files"]:
        if counts.get(name, 0) != 0:
            continue
        candidate = Path(name)
        if candidate.is_absolute():
            continue
        try:
            root, inner, _label = split_corpus_name(name, docs_dir)
            live = (root / inner).resolve()
            live.relative_to(root)
        except (OSError, ValueError, LookupError):
            continue
        if not live.is_file():
            continue
        rows.append({"name": name, "state": "indexed", "chunk_count": 0})
    return rows


def save_upload(filename: str, data: bytes, docs_dir: Path | None = None) -> str:
    docs_dir = docs_dir or DOCS_DIR
    try:
        name = safe_md_name(filename)
    except UnsafeNameError as exc:
        raise UploadError(str(exc)) from exc
    if not data:
        raise UploadError("Empty file.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise UploadError("File larger than 1 MB.")
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / name).write_bytes(data)
    return name


def live_path(name: str, docs_dir: Path | None = None) -> tuple[Path, str]:
    """Resolved file and its posix-relative name. Rejects paths outside the corpus.

    With several DOCS_DIR folders the first segment of the name is the
    folder label, and the file must stay inside that folder. A name whose
    label matches no usable folder is a missing file.
    """
    rel = safe_md_relpath(name)
    try:
        root, inner, _label = split_corpus_name(rel, docs_dir)
    except LookupError as exc:
        raise FileNotFoundError(rel) from exc
    path = (root / inner).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise UnsafeNameError("Unsafe filename.") from exc
    return path, rel


def file_mtime(path: Path) -> tuple[str | None, int | None]:
    if not path.is_file():
        return None, None
    st = path.stat()
    iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
    return iso, st.st_mtime_ns


def read_doc(name: str, docs_dir: Path | None = None) -> dict:
    path, rel = live_path(name, docs_dir)
    if not path.is_file():
        raise FileNotFoundError(rel)
    iso, _ns = file_mtime(path)
    return {"name": rel, "body": path.read_text(encoding="utf-8"), "mtime": iso}


def write_doc(name: str, data: bytes, docs_dir: Path | None = None) -> str:
    """Atomic replace. A crash before replace leaves the previous file in place."""
    if not data:
        raise UploadError("Empty file.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise UploadError("File larger than 1 MB.")
    path, rel = live_path(name, docs_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    return rel


def search_phrases(
    query: str,
    docs_dir: Path | None = None,
    limit: int = 30,
) -> list[dict]:
    """Exact line matches. This is the search between a filename filter and Ask."""
    needle = (query or "").strip().lower()
    if len(needle) < 2:
        return []
    hits: list[dict] = []
    for path, rel in corpus_markdown_paths(docs_dir):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if needle not in line.lower():
                continue
            hits.append({"name": rel, "line": number, "text": line.strip()[:240]})
            if len(hits) >= limit:
                return hits
    return hits


def _in_scope(source_file: str, scope: str | None) -> bool:
    """Same scope rule as retrieval, without importing retrieve.

    Empty scope matches everything. A markdown, PDF, or image scope is an
    exact path. Anything else is that folder prefix.
    """
    if not scope:
        return True
    from media import is_file_scope

    if is_file_scope(scope):
        return source_file == scope
    prefix = scope.rstrip("/")
    return source_file == prefix or source_file.startswith(prefix + "/")


def _heading_text(line: str) -> str | None:
    if not line.startswith("## "):
        return None
    text = line[3:].replace("`", "").replace("*", "").strip()
    if len(text) < 8 or len(text) > 120:
        return None
    return text


_QUESTION_START = {
    "what", "how", "when", "where", "who", "why",
    "can", "does", "do", "is", "are", "should", "which",
}


def _is_question(text: str) -> bool:
    if text.endswith("?"):
        return True
    first = text.split(" ", 1)[0].lower().strip(":")
    return first in _QUESTION_START


def heading_questions(
    scope: str | None = None,
    docs_dir: Path | None = None,
    limit: int = 5,
) -> list[dict]:
    """Heading buttons for an empty Ask thread.

    Walking files in path order would fill the row from the first note.
    Round-robin keeps a later file visible. Backtick and star marks are
    not part of the question, and a very short line is not a heading
    worth suggesting. A heading that does not read as a question is
    skipped. An empty row is allowed.
    """
    queues: list[tuple[str, list[str]]] = []
    for path, rel in corpus_markdown_paths(docs_dir):
        if not _in_scope(rel, scope):
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        headings: list[str] = []
        for line in lines:
            question = _heading_text(line)
            if question is None or not _is_question(question):
                continue
            headings.append(question)
            if len(headings) >= 8:
                break
        if headings:
            queues.append((rel, headings))
    picked: list[dict] = []
    if limit < 1:
        return picked
    depth = 0
    while len(picked) < limit:
        grew = False
        for rel, headings in queues:
            if depth >= len(headings):
                continue
            picked.append({"question": headings[depth], "scope": rel})
            grew = True
            if len(picked) >= limit:
                break
        if not grew:
            break
        depth += 1
    return picked


def upload_roots() -> list[dict]:
    """Labeled folders an upload can target. Empty unless several are configured."""
    if not multi_docs():
        return []
    return [{"label": label, "path": str(root)} for root, label in docs_roots()]


def upload_target(docs_root: str) -> str:
    """Label prefix for a new upload, or "" when one folder is configured.

    With several folders the caller must name one of their labels.
    """
    roots = upload_roots()
    if not roots:
        return ""
    chosen = (docs_root or "").strip()
    if not chosen:
        raise UploadError("Choose a target folder.")
    if chosen not in {row["label"] for row in roots}:
        raise UploadError("That folder is not a configured DOCS_DIR folder.")
    return chosen


def delete_doc(name: str, docs_dir: Path | None = None) -> None:
    path, rel = live_path(name, docs_dir)
    if not path.is_file():
        raise FileNotFoundError(rel)
    path.unlink()
