"""
Splits markdown docs into overlapping chunks for embedding.

Strategy: split on markdown headings first (structure-aware). A body of
CHUNK_SIZE characters or fewer stays one window. Short ## sections are
not merged. A longer body ends on the last blank line in the second half
of the window, else the last newline there, else a hard character cut.
The next window starts at that end minus the overlap. Blind fixed-size
chunking (splitting every N characters regardless of structure) is the
naive baseline this avoids -- it routinely cuts a sentence or a Q/A pair
in half, which is one of the most common causes of bad retrieval in real
RAG systems.
"""

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Shell exports take precedence (override=False). Missing file is a no-op.
load_dotenv(Path(__file__).parent / ".env")

CHUNK_SIZE = 800  # target characters per chunk
CHUNK_OVERLAP = 150  # characters of overlap between consecutive chunks
SECTION_PROMPT_MAX = 4000  # body chars of a section sent when a hit is expanded
_ROOT = Path(__file__).resolve().parent


def _resolve_one(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = _ROOT / path
    return path.resolve()


def resolve_docs_dir() -> Path:
    """First corpus folder: DOCS_DIR env, else src/docs.

    Relative values are from src/, not cwd. ~ expands. Blank is unset.
    When DOCS_DIR is a JSON list, this is the first usable folder. Code
    that walks the corpus uses docs_roots() so every folder is included.
    """
    raw = (os.environ.get("DOCS_DIR") or "").strip()
    if not raw:
        return (_ROOT / "docs").resolve()
    if raw.startswith("["):
        roots = docs_roots()
        return roots[0][0] if roots else _NO_CORPUS
    return _resolve_one(raw)


# Not a directory, so every walk over it finds nothing.
_NO_CORPUS = _ROOT / ".docs-dir-no-usable-folder"
_warned: set[str] = set()


def _warn_once(message: str) -> None:
    if message in _warned:
        return
    _warned.add(message)
    print(f"DOCS_DIR: {message}", file=sys.stderr)


def _unusable(path: Path) -> str | None:
    try:
        if not path.exists():
            return "missing"
        if not path.is_dir():
            return "not a folder"
        with os.scandir(path):
            pass
    except OSError:
        return "unreadable"
    return None


def _label(path: Path) -> str:
    """Folder name as one safe path segment. Hidden names would be rejected."""
    name = path.name
    if not name or name in (".", ".."):
        return "folder"
    if name.startswith("."):
        return "folder" + name
    return name


def docs_roots() -> list[tuple[Path, str]]:
    """Usable corpus folders as (resolved folder, label).

    DOCS_DIR unset: src/docs. A plain path: that folder, as before, even
    when it is missing. A JSON array of folder paths: each entry that is
    an existing, readable folder. Any other entry is skipped with a
    warning, and the same folder listed twice is kept once. The label is
    "" unless two or more distinct folders are listed; then it is the
    folder name, with -2, -3, ... added when names repeat. Labels follow
    list order and count skipped folders, so a folder that is away for a
    while keeps the other labels stable. No usable folder returns [].
    """
    raw = (os.environ.get("DOCS_DIR") or "").strip()
    if not raw:
        return [((_ROOT / "docs").resolve(), "")]
    if not raw.startswith("["):
        return [(_resolve_one(raw), "")]
    try:
        entries = json.loads(raw)
    except ValueError:
        _warn_once("value starts with '[' but is not a valid JSON array. No folders loaded.")
        return []

    distinct: list[Path] = []
    for entry in entries:
        if not isinstance(entry, str) or not entry.strip():
            _warn_once(f"skipped {entry!r}: not a folder path.")
            continue
        try:
            path = _resolve_one(entry.strip())
        except (OSError, RuntimeError, ValueError):
            _warn_once(f"skipped {entry!r}: not a usable path.")
            continue
        if path in distinct:
            _warn_once(f"skipped {entry!r}: same folder listed twice.")
            continue
        distinct.append(path)

    labels: dict[Path, str] = {}
    taken: set[str] = set()
    for path in distinct:
        base = _label(path)
        label, n = base, 2
        while label in taken:
            label = f"{base}-{n}"
            n += 1
        taken.add(label)
        labels[path] = label

    usable: list[Path] = []
    for path in distinct:
        reason = _unusable(path)
        if reason:
            _warn_once(f"skipped {path}: {reason}.")
            continue
        usable.append(path)
    if not usable:
        _warn_once("no usable folder in the list. The corpus is empty.")
        return []
    if len(distinct) < 2:
        return [(usable[0], "")]
    return [(path, labels[path]) for path in usable]


def multi_docs() -> bool:
    """True when source_file names carry a folder label."""
    return any(label for _root, label in docs_roots())


def corpus_roots(docs_dir: Path | None = None) -> list[tuple[Path, str]]:
    """Configured roots, or one explicit folder with no label.

    None means the configured DOCS_DIR folders, which may be several.
    """
    if docs_dir is None:
        return docs_roots()
    return [(docs_dir.resolve(), "")]


def corpus_markdown_paths(docs_dir: Path | None = None) -> list[tuple[Path, str]]:
    """markdown_paths across every corpus folder, names prefixed when labeled.

    A file reached from two folders (one nested in the other, or a symlink)
    is listed once, under the first folder.
    """
    found: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for root, label in corpus_roots(docs_dir):
        for path, rel in markdown_paths(root):
            if path in seen:
                continue
            seen.add(path)
            found.append((path, f"{label}/{rel}" if label else rel))
    found.sort(key=lambda item: item[1])
    return found


def split_corpus_name(name: str, docs_dir: Path | None = None) -> tuple[Path, str, str]:
    """(folder, name inside that folder, label) for a corpus name.

    Without labels the folder is the only root and the name is unchanged.
    With labels the first segment picks the folder. Raises LookupError when
    no labeled folder matches, the name is only a label, or no folder is
    usable.
    """
    roots = corpus_roots(docs_dir)
    if not roots:
        raise LookupError(name)
    if not roots[0][1]:
        return roots[0][0], name, ""
    label, _sep, rest = name.partition("/")
    for root, root_label in roots:
        if root_label == label:
            if not rest:
                raise LookupError(name)
            return root, rest, label
    raise LookupError(name)


@dataclass
class Chunk:
    text: str
    source_file: str
    heading: str
    chunk_id: str
    section_text: str = ""


def _split_into_sections(text: str) -> list[tuple[str, str]]:
    """Split markdown into (heading, body) pairs using ## headings."""
    parts = re.split(r"\n(?=## )", text)
    sections = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        lines = part.split("\n", 1)
        heading = lines[0].lstrip("#").strip()
        body = lines[1].strip() if len(lines) > 1 else ""
        sections.append((heading, body))
    return sections


def _char_spans(text: str, size: int, overlap: int) -> list[tuple[int, int]]:
    spans = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        spans.append((start, end))
        if end >= len(text):
            break
        start = end - overlap
    return spans


def _snap_end(text: str, start: int, hard: int) -> int:
    """Last paragraph or line break in the second half of the window.

    The index is exclusive, so the window includes that break.
    """
    window = text[start:hard]
    floor = int(len(window) * 0.5)
    blank = window.rfind("\n\n")
    if blank >= floor:
        return start + blank + 2
    line = window.rfind("\n")
    if line >= floor:
        return start + line + 1
    return hard


def _window_spans(text: str, size: int, overlap: int) -> list[tuple[int, int]]:
    if len(text) <= size:
        return [(0, len(text))]
    if "\n" not in text:
        return _char_spans(text, size, overlap)
    spans = []
    start = 0
    while start < len(text):
        hard = min(start + size, len(text))
        end = hard if hard >= len(text) else _snap_end(text, start, hard)
        if end <= start:
            end = hard
        spans.append((start, end))
        if end >= len(text):
            break
        nxt = end - overlap
        if nxt <= start:
            nxt = end
        start = nxt
    return spans


def _sliding_window(text: str, size: int, overlap: int) -> list[str]:
    return [text[start:end] for start, end in _window_spans(text, size, overlap)]


def _section_excerpt(body: str, window_start: int, limit: int = SECTION_PROMPT_MAX) -> str:
    """Body slice that contains the matched window, capped for the prompt."""
    if len(body) <= limit:
        return body
    start = min(max(0, window_start), len(body) - limit)
    return body[start : start + limit]


def markdown_paths(docs_dir: Path) -> list[tuple[Path, str]]:
    """Resolved files and posix-relative names under docs_dir.

    Recurses. Skips hidden path parts (`.git`, `.obsidian`, `.draft.md`)
    and anything that resolves outside docs_dir (symlink escape).
    """
    root = docs_dir.resolve()
    if not root.is_dir():
        return []
    found: list[tuple[Path, str]] = []
    for path in root.rglob("*.md"):
        if not path.is_file():
            continue
        try:
            resolved = path.resolve()
            rel = resolved.relative_to(root)
        except ValueError:
            continue
        if any(part.startswith(".") for part in rel.parts):
            continue
        found.append((resolved, rel.as_posix()))
    found.sort(key=lambda item: item[1])
    return found


def windowed_chunks(
    body: str,
    *,
    source_file: str,
    heading: str,
    id_stem: str,
    section_index: int,
) -> list[Chunk]:
    """Split one already-headed section with the markdown window rule.

    PDF pages and image OCR call this too. They do not go through
    `_split_into_sections`, so a line that looks like `## ` stays inside
    the body. A blank body returns no chunks.
    """
    chunks = []
    spans = _window_spans(body, CHUNK_SIZE, CHUNK_OVERLAP)
    for j, (start, end) in enumerate(spans):
        piece = body[start:end]
        if not piece.strip():
            continue
        excerpt = _section_excerpt(body, start).strip()
        chunks.append(
            Chunk(
                text=f"{heading}\n{piece.strip()}",
                source_file=source_file,
                heading=heading,
                chunk_id=f"{id_stem}_{section_index}_{j}",
                section_text=f"{heading}\n{excerpt}",
            )
        )
    return chunks


def chunk_document(path: Path, *, source_file: str | None = None) -> list[Chunk]:
    raw = path.read_text()
    title_match = re.match(r"# (.+)", raw)
    doc_title = title_match.group(1).strip() if title_match else path.stem

    body = re.sub(r"^# .+\n", "", raw, count=1).strip()
    sections = _split_into_sections(body) or [("", body)]
    rel = source_file if source_file is not None else path.name
    id_stem = Path(rel).with_suffix("").as_posix().replace("/", "_")

    chunks = []
    for i, (heading, section_text) in enumerate(sections):
        full_heading = f"{doc_title} > {heading}" if heading else doc_title
        chunks.extend(
            windowed_chunks(
                section_text,
                source_file=rel,
                heading=full_heading,
                id_stem=id_stem,
                section_index=i,
            )
        )
    return chunks


def chunk_directory(docs_dir: Path) -> list[Chunk]:
    all_chunks = []
    for path, rel in markdown_paths(docs_dir):
        all_chunks.extend(chunk_document(path, source_file=rel))
    return all_chunks


if __name__ == "__main__":
    docs = corpus_markdown_paths()
    chunks = [c for path, rel in docs for c in chunk_document(path, source_file=rel)]
    print(f"{len(chunks)} chunks from {len(docs)} docs\n")
    for c in chunks[:5]:
        print(f"[{c.chunk_id}] ({len(c.text)} chars)\n{c.text[:200]}\n---")
