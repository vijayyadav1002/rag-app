"""PDF text and image text, without a second copy of the file.

Writing a sibling markdown file on Re-index would let search cite text the
open file no longer contains, and it would write the notes folder. PDF text
comes from the text layer, and from local OCR of embedded images when that
layer is empty. A page that already has text is not OCR'd. Image text comes
from the same OCR pass on a downscaled copy. Both become ordinary chunks.
The original file stays what a citation opens. A photo with no words, or a
page with no text and no readable embedded image, adds no chunks. The chat
model is not asked to look at the picture.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from chunk import (
    chunk_document,
    corpus_markdown_paths,
    corpus_roots,
    markdown_paths,
    split_corpus_name,
    windowed_chunks,
)
from library import UnsafeNameError, file_digest, safe_folder, safe_md_relpath

MEDIA_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
}

MAX_MEDIA_BYTES = 50_000_000
MAX_PDF_PAGES = 100
OCR_MAX_EDGE = 2048
FILE_SCOPE_SUFFIXES = (".md", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp")
PAGE_CAP_WARNING = "Only the first 100 pages were indexed."
NO_TEXT_WARNING = "No text extracted."
STAGE_DIR = Path(__file__).resolve().parent / "media_stage"
_ocr = None
_ocr_lock = threading.Lock()


class MediaPathError(ValueError):
    """Traversal, a hidden segment, a disallowed suffix, or a non-file."""


class MediaTooLarge(ValueError):
    """Upload or staged bytes exceed MAX_MEDIA_BYTES. Raised before pypdf."""


class PdfExtractError(Exception):
    """The PDF could not be read or decrypted. Not an empty text layer."""


class ImageExtractError(Exception):
    """The image could not be decoded. Not an empty OCR result."""


@dataclass(frozen=True)
class _PdfPage:
    number: int
    text: str


@dataclass(frozen=True)
class MediaFile:
    path: Path
    rel: str
    kind: Literal["image", "pdf"]


@dataclass(frozen=True)
class MediaBytes:
    rel: str
    filename: str
    content_type: str
    body: bytes


@dataclass(frozen=True)
class Corpus:
    """Chunks a build may embed, and the files list it must publish.

    `files` includes every PDF and image on disk, even when the text is empty.
    `warnings` may be the page cap, the no-text sentence, or both. It is not
    retrieved.
    """

    chunks: tuple
    files: tuple[str, ...]
    warnings: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class StagedMedia:
    rel: str
    op: Literal["upsert", "delete"]
    kind: Literal["image", "pdf"]
    size: int
    content_type: str


def upload_kind(filename: str) -> Literal["markdown", "image", "pdf"]:
    """Classify an upload basename. Does not read the disk."""
    if not filename or "\x00" in filename or "/" in filename or "\\" in filename:
        raise MediaPathError("Unsafe filename.")
    base = Path(filename).name
    if base != filename or base in (".", "..") or base.startswith("."):
        raise MediaPathError("Unsafe filename.")
    lower = base.lower()
    if lower.endswith(".md") and len(base) >= 4:
        return "markdown"
    suffix = Path(base).suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    if suffix in MEDIA_TYPES:
        return "image"
    raise MediaPathError("Only .md, .pdf, and image files are allowed.")


def media_relpath(name: str) -> str:
    """Posix corpus path the byte route may open. Markdown is not media."""
    if not name or "\x00" in name or "\\" in name:
        raise MediaPathError("Unsafe filename.")
    path = Path(name)
    if path.is_absolute() or path.anchor:
        raise MediaPathError("Unsafe filename.")
    parts = path.parts
    if not parts or any(part in (".", "..") or part.startswith(".") for part in parts):
        raise MediaPathError("Unsafe filename.")
    suffix = path.suffix.lower()
    if suffix not in MEDIA_TYPES:
        raise MediaPathError("Only image and PDF files can be opened.")
    return path.as_posix()


def is_file_scope(name: str) -> bool:
    """True when retrieval should match this path exactly, not as a folder."""
    lower = name.lower()
    return any(lower.endswith(suffix) for suffix in FILE_SCOPE_SUFFIXES)


def indexable_relpath(name: str) -> str:
    """Posix path a re-index may name: markdown, PDF, or an image."""
    suffix = Path(name).suffix.lower() if isinstance(name, str) else ""
    if suffix == ".md":
        try:
            return safe_md_relpath(name)
        except UnsafeNameError as exc:
            raise MediaPathError(str(exc)) from exc
    if suffix in MEDIA_TYPES:
        return media_relpath(name)
    raise MediaPathError("Only .md, .pdf, and image files can be indexed.")


def inline_filename(name: str) -> str:
    base = Path(name).name.replace('"', "").replace("\r", "").replace("\n", "")
    return f'inline; filename="{base}"'


def _contained(root: Path, rel: str) -> Path:
    path = (root / rel).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise MediaPathError("Unsafe filename.") from exc
    return path


def open_media(name: str, docs_dir: Path | None = None) -> MediaBytes:
    """Read one live corpus file for GET /api/media/{name}."""
    rel = media_relpath(name)
    try:
        root, inner, _label = split_corpus_name(rel, docs_dir)
    except LookupError as exc:
        raise FileNotFoundError(rel) from exc
    path = _contained(root, inner)
    if not path.exists():
        raise FileNotFoundError(rel)
    if not path.is_file():
        raise MediaPathError("Unsafe filename.")
    suffix = Path(rel).suffix.lower()
    return MediaBytes(rel, Path(rel).name, MEDIA_TYPES[suffix], path.read_bytes())


def open_staged_media(name: str, stage_dir: Path | None = None) -> MediaBytes:
    """Read one staged image or PDF. The live corpus is not consulted."""
    folder, meta = _load_staged(name, stage_dir)
    rel = str(meta.get("rel") or "")
    if meta.get("op") != "upsert":
        raise FileNotFoundError(rel or name)
    blob_path = folder / "blob"
    if not blob_path.is_file():
        raise FileNotFoundError(rel or name)
    checked = media_relpath(rel)
    suffix = Path(checked).suffix.lower()
    return MediaBytes(checked, Path(checked).name, MEDIA_TYPES[suffix], blob_path.read_bytes())


def media_paths(docs_dir: Path) -> list[MediaFile]:
    """Live images and PDFs under docs_dir, sorted by relative path."""
    root = docs_dir.resolve()
    if not root.is_dir():
        return []
    found: list[MediaFile] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix not in MEDIA_TYPES:
            continue
        try:
            resolved = path.resolve()
            rel = resolved.relative_to(root)
        except ValueError:
            continue
        if any(part.startswith(".") for part in rel.parts):
            continue
        kind: Literal["image", "pdf"] = "pdf" if suffix == ".pdf" else "image"
        found.append(MediaFile(resolved, rel.as_posix(), kind))
    found.sort(key=lambda item: item.rel)
    return found


def corpus_media_paths(docs_dir: Path | None = None) -> list[MediaFile]:
    """media_paths across every corpus folder, names prefixed when labeled.

    A file reached from two folders is listed once, under the first folder.
    """
    found: list[MediaFile] = []
    seen: set[Path] = set()
    for root, label in corpus_roots(docs_dir):
        for item in media_paths(root):
            if item.path in seen:
                continue
            seen.add(item.path)
            rel = f"{label}/{item.rel}" if label else item.rel
            found.append(MediaFile(item.path, rel, item.kind))
    found.sort(key=lambda item: item.rel)
    return found


def corpus_file(name: str, docs_dir: Path | None = None) -> Path | None:
    """Live path of a corpus name, or None when it is outside its folder."""
    try:
        root, inner, _label = split_corpus_name(name, docs_dir)
        path = (root / inner).resolve()
        path.relative_to(root)
    except (LookupError, OSError, ValueError):
        return None
    return path


def _clean_page(text: str | None) -> str:
    if not text:
        return ""
    return text.replace("\x00", "").replace("\f", "\n")


def _extract_pdf_pages(path: Path, source_file: str) -> tuple[list[_PdfPage], bool]:
    """Text layer, capped. A read or decrypt failure raises PdfExtractError.

    A page that has no text, or whose own extract fails, is an empty string.
    That is not a failure of the file. A missing pypdf install is
    MediaPathError. Callers stop at collect_corpus and collect_named.
    """
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError as exc:
        raise MediaPathError("pypdf is not installed.") from exc
    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            try:
                opened = reader.decrypt("")
            except Exception as exc:
                raise PdfExtractError(f"Could not read {source_file}.") from exc
            if not opened:
                raise PdfExtractError(f"Could not read {source_file}.")
        total = len(reader.pages)
    except PdfExtractError:
        raise
    except (PdfReadError, OSError, ValueError, TypeError) as exc:
        raise PdfExtractError(f"Could not read {source_file}.") from exc
    truncated = total > MAX_PDF_PAGES
    pages: list[_PdfPage] = []
    for number in range(1, min(total, MAX_PDF_PAGES) + 1):
        try:
            raw = reader.pages[number - 1].extract_text()
        except Exception:
            raw = ""
        pages.append(_PdfPage(number, _clean_page(raw)))
    return pages, truncated


def _embedded_image_text(page, source_file: str) -> str:
    """OCR image XObjects on one page. A bad image is skipped."""
    try:
        images = list(page.images)
    except Exception:
        return ""
    parts: list[str] = []
    for image in images:
        data = getattr(image, "data", None)
        if not isinstance(data, (bytes, bytearray)) or not data:
            continue
        try:
            text = _ocr_image_bytes(bytes(data), source_file)
        except ImageExtractError:
            continue
        if text.strip():
            parts.append(text.strip())
    return "\n".join(parts)


def _ocr_empty_pages(path: Path, source_file: str, numbers: set[int]) -> dict[int, str]:
    """Best-effort OCR for page numbers that had no text layer.

    A reader failure here is PdfExtractError, same as the text pass.
    A missing OCR dependency is MediaPathError and fails the file, so a
    rebuild does not replace the last good index. A single image failure
    is an empty string for that page.
    """
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise MediaPathError("pypdf is not installed.") from exc
    try:
        reader = PdfReader(str(path))
    except Exception as exc:
        raise PdfExtractError(f"Could not read {source_file}.") from exc
    found: dict[int, str] = {}
    for number in sorted(numbers):
        if number < 1 or number > len(reader.pages):
            continue
        try:
            found[number] = _embedded_image_text(reader.pages[number - 1], source_file)
        except PdfExtractError:
            raise
        except MediaPathError:
            raise
        except Exception:
            found[number] = ""
    return found


def _pdf_chunks(path: Path, source_file: str) -> tuple[list, str | None]:
    pages, truncated = _extract_pdf_pages(path, source_file)
    # Second pass only for pages the text layer left empty. page.images
    # needs the reader, so extract those page objects here.
    empty_numbers = [page.number for page in pages if not page.text.strip()]
    ocr_text: dict[int, str] = {}
    if empty_numbers:
        ocr_text = _ocr_empty_pages(path, source_file, set(empty_numbers))
    stem = Path(source_file).stem
    id_stem = Path(source_file).with_suffix("").as_posix().replace("/", "_")
    chunks = []
    for page in pages:
        text = page.text if page.text.strip() else ocr_text.get(page.number, "")
        if not text.strip():
            continue
        heading = f"{stem} > Page {page.number}"
        chunks.extend(
            windowed_chunks(
                text,
                source_file=source_file,
                heading=heading,
                id_stem=id_stem,
                section_index=page.number,
            )
        )
    messages = []
    if not chunks:
        messages.append(NO_TEXT_WARNING)
    if truncated:
        messages.append(PAGE_CAP_WARNING)
    warning = " ".join(messages) or None
    return chunks, warning


def _ocr_engine():
    """Load RapidOCR once. The models ship inside the package."""
    global _ocr
    if _ocr is not None:
        return _ocr
    with _ocr_lock:
        if _ocr is None:
            try:
                from rapidocr_onnxruntime import RapidOCR
            except ImportError as exc:
                raise MediaPathError("rapidocr is not installed.") from exc
            _ocr = RapidOCR()
    return _ocr


def _prepare_pil(im, source_file: str):
    """First frame, on white, longest side at most OCR_MAX_EDGE.

    A transparent PNG composites onto white. Converting straight to RGB
    paints that text onto black, and the recognizer then sees nothing.
    """
    try:
        from PIL import Image
    except ImportError as exc:
        raise MediaPathError("Pillow is not installed.") from exc
    try:
        im.seek(0)
        if im.format == "JPEG" and max(im.size) > OCR_MAX_EDGE:
            im.draft("RGB", (OCR_MAX_EDGE, OCR_MAX_EDGE))
        if max(im.size) > OCR_MAX_EDGE:
            im.thumbnail((OCR_MAX_EDGE, OCR_MAX_EDGE))
        rgba = im.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    except (OSError, ValueError) as exc:
        raise ImageExtractError(f"Could not read {source_file}.") from exc


def _prepare_image(path: Path, source_file: str):
    """Open one image file and hand it to the shared Pillow prep."""
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError as exc:
        raise MediaPathError("Pillow is not installed.") from exc
    try:
        with Image.open(path) as im:
            return _prepare_pil(im, source_file)
    except ImageExtractError:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ImageExtractError(f"Could not read {source_file}.") from exc


def _recognize(canvas, source_file: str) -> str:
    """RapidOCR one RGB canvas. Empty recognition is an empty string."""
    try:
        import numpy as np

        result, _elapse = _ocr_engine()(np.asarray(canvas))
    except (ImageExtractError, MediaPathError):
        raise
    except Exception as exc:
        raise ImageExtractError(f"Could not read {source_file}.") from exc
    return "\n".join(_ocr_lines(result))


def _ocr_image_bytes(data: bytes, source_file: str) -> str:
    """OCR one encoded image. Empty recognition is an empty string.

    A decode failure raises ImageExtractError. Callers that own one page
    catch that and skip the page.
    """
    if len(data) > MAX_MEDIA_BYTES:
        return ""
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError as exc:
        raise MediaPathError("Pillow is not installed.") from exc
    try:
        with Image.open(io.BytesIO(data)) as im:
            canvas = _prepare_pil(im, source_file)
    except ImageExtractError:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ImageExtractError(f"Could not read {source_file}.") from exc
    return _recognize(canvas, source_file)


def _ocr_lines(result) -> list[str]:
    if not result:
        return []
    lines = []
    for item in result:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        text = item[1]
        if not isinstance(text, str):
            continue
        text = text.strip()
        if text:
            lines.append(text)
    return lines


def _image_text(path: Path, source_file: str) -> str:
    """OCR one image file. Empty recognition is an empty string."""
    return _recognize(_prepare_image(path, source_file), source_file)


def _image_chunks(path: Path, source_file: str) -> tuple[list, str | None]:
    """OCR one image into the same windows a PDF page uses.

    An empty result is the no-text warning, not the page cap.
    """
    text = _image_text(path, source_file)
    if not text.strip():
        return [], NO_TEXT_WARNING
    stem = Path(source_file).stem
    id_stem = Path(source_file).with_suffix("").as_posix().replace("/", "_")
    heading = f"{stem} > Image"
    chunks = windowed_chunks(
        text,
        source_file=source_file,
        heading=heading,
        id_stem=id_stem,
        section_index=1,
    )
    return chunks, None


def collect_corpus(docs_dir: Path) -> Corpus:
    """Markdown windows, then PDF and image windows. Does not write the index."""
    chunks = []
    files: list[str] = []
    warnings: list[tuple[str, str]] = []
    for path, rel in corpus_markdown_paths(docs_dir):
        produced = chunk_document(path, source_file=rel)
        chunks.extend(produced)
        if produced:
            files.append(rel)
    for item in corpus_media_paths(docs_dir):
        if item.kind == "pdf":
            produced, warning = _pdf_chunks(item.path, item.rel)
        else:
            produced, warning = _image_chunks(item.path, item.rel)
        chunks.extend(produced)
        files.append(item.rel)
        if warning:
            warnings.append((item.rel, warning))
    return Corpus(tuple(chunks), tuple(sorted(set(files))), tuple(warnings))


def collect_named(docs_dir: Path, rels: tuple[str, ...]) -> Corpus:
    """Plan for paths rebuild_paths already checked. Does not walk the corpus."""
    if not rels:
        return Corpus((), ())
    chunks = []
    files: list[str] = []
    warnings: list[tuple[str, str]] = []
    for rel in rels:
        checked = indexable_relpath(rel)
        try:
            root, inner, _label = split_corpus_name(checked, docs_dir)
        except LookupError:
            continue
        path = _contained(root, inner)
        if not path.is_file():
            continue
        if checked.lower().endswith(".md"):
            produced = chunk_document(path, source_file=checked)
            chunks.extend(produced)
            if produced:
                files.append(checked)
            continue
        if Path(checked).suffix.lower() == ".pdf":
            produced, warning = _pdf_chunks(path, checked)
        else:
            produced, warning = _image_chunks(path, checked)
        chunks.extend(produced)
        files.append(checked)
        if warning:
            warnings.append((checked, warning))
    return Corpus(tuple(chunks), tuple(sorted(set(files))), tuple(warnings))


def _stage_root(stage_dir: Path | None) -> Path:
    return (stage_dir or STAGE_DIR).resolve()


def _stage_folder(stage_dir: Path | None, rel: str) -> Path:
    root = _stage_root(stage_dir)
    key = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:32]
    folder = (root / key).resolve()
    try:
        folder.relative_to(root)
    except ValueError as exc:
        raise MediaPathError("Unsafe filename.") from exc
    return folder


def _read_meta(folder: Path) -> dict | None:
    path = folder / "meta.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _staged_from_meta(meta: dict) -> StagedMedia:
    rel = media_relpath(str(meta.get("rel") or ""))
    op = meta.get("op")
    if op not in ("upsert", "delete"):
        raise MediaPathError("Unsafe filename.")
    kind = meta.get("kind")
    if kind not in ("image", "pdf"):
        raise MediaPathError("Unsafe filename.")
    size = meta.get("size")
    if not isinstance(size, int) or size < 0:
        size = 0
    content_type = MEDIA_TYPES[Path(rel).suffix.lower()]
    return StagedMedia(rel, op, kind, size, content_type)


def _write_stage(folder: Path, meta: dict, blob: bytes | None) -> None:
    folder.parent.mkdir(parents=True, exist_ok=True)
    tmp = folder.with_name(folder.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir()
    (tmp / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if blob is not None:
        (tmp / "blob").write_bytes(blob)
    if folder.exists():
        shutil.rmtree(folder)
    tmp.rename(folder)


def _drop_stage(folder: Path) -> None:
    if folder.exists():
        shutil.rmtree(folder)


def _load_staged(name: str, stage_dir: Path | None) -> tuple[Path, dict]:
    rel = media_relpath(name)
    folder = _stage_folder(stage_dir, rel)
    meta = _read_meta(folder)
    if not meta or meta.get("rel") != rel:
        raise FileNotFoundError(rel)
    return folder, meta


def stage_media(
    filename: str,
    data: bytes,
    *,
    folder: str = "",
    docs_dir: Path | None = None,
    stage_dir: Path | None = None,
    docs_root: str = "",
) -> StagedMedia:
    """Park image or PDF bytes outside the corpus until Approve."""
    del docs_dir  # The corpus is not written here. Approve is the gate.
    kind = upload_kind(filename)
    if kind == "markdown":
        raise MediaPathError("Only image and PDF files can be staged here.")
    base = Path(filename).name
    try:
        prefix = safe_folder(folder) if folder else ""
    except UnsafeNameError as exc:
        raise MediaPathError(str(exc)) from exc
    rel = media_relpath(prefix + "/" + base if prefix else base)
    if docs_root:
        # Several DOCS_DIR folders: the chosen label names the target folder.
        rel = media_relpath(docs_root + "/" + rel)
    if not data:
        raise MediaPathError("Empty file.")
    if len(data) > MAX_MEDIA_BYTES:
        raise MediaTooLarge("File larger than 50 MB.")
    content_type = MEDIA_TYPES[Path(rel).suffix.lower()]
    meta = {
        "rel": rel,
        "op": "upsert",
        "kind": kind,
        "size": len(data),
        "content_type": content_type,
    }
    _write_stage(_stage_folder(stage_dir, rel), meta, data)
    return StagedMedia(rel, "upsert", kind, len(data), content_type)


def stage_delete(
    name: str,
    *,
    docs_dir: Path | None = None,
    stage_dir: Path | None = None,
) -> StagedMedia:
    """Park a delete of a live image or PDF. Does not remove the live file."""
    rel = media_relpath(name)
    try:
        root, inner, _label = split_corpus_name(rel, docs_dir)
    except LookupError as exc:
        raise FileNotFoundError(rel) from exc
    path = _contained(root, inner)
    if not path.is_file():
        raise FileNotFoundError(rel)
    kind: Literal["image", "pdf"] = "pdf" if path.suffix.lower() == ".pdf" else "image"
    content_type = MEDIA_TYPES[path.suffix.lower()]
    meta = {
        "rel": rel,
        "op": "delete",
        "kind": kind,
        "size": 0,
        "content_type": content_type,
        "digest": file_digest(path),
    }
    _write_stage(_stage_folder(stage_dir, rel), meta, None)
    return StagedMedia(rel, "delete", kind, 0, content_type)


def pending_media(stage_dir: Path | None = None) -> list[StagedMedia]:
    root = _stage_root(stage_dir)
    if not root.is_dir():
        return []
    items: list[StagedMedia] = []
    for folder in root.iterdir():
        if not folder.is_dir() or folder.name.startswith("."):
            continue
        try:
            resolved = folder.resolve()
            resolved.relative_to(root)
        except ValueError:
            continue
        meta = _read_meta(folder)
        if not meta:
            continue
        try:
            items.append(_staged_from_meta(meta))
        except MediaPathError:
            continue
    items.sort(key=lambda item: item.rel)
    return items


def _atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def approve_media(
    name: str,
    *,
    docs_dir: Path | None = None,
    stage_dir: Path | None = None,
) -> None:
    """Make one staged media op live. Does not rebuild the index."""
    folder, meta = _load_staged(name, stage_dir)
    rel = str(meta.get("rel") or "")
    checked = media_relpath(rel)
    try:
        root, inner, _label = split_corpus_name(checked, docs_dir)
    except LookupError as exc:
        raise FileNotFoundError(checked) from exc
    path = _contained(root, inner)
    op = meta.get("op")
    if op == "delete":
        if not path.is_file():
            _drop_stage(folder)
            return
        recorded = meta.get("digest")
        if not isinstance(recorded, str) or file_digest(path) != recorded:
            raise MediaPathError("The live file changed since this draft was staged.")
        path.unlink()
        _drop_stage(folder)
        return
    if op != "upsert":
        raise MediaPathError("Unsafe filename.")
    blob_path = folder / "blob"
    if not blob_path.is_file():
        raise FileNotFoundError(rel)
    data = blob_path.read_bytes()
    if len(data) > MAX_MEDIA_BYTES:
        raise MediaTooLarge("File larger than 50 MB.")
    _atomic_bytes(path, data)
    _drop_stage(folder)


def reject_media(name: str, *, stage_dir: Path | None = None) -> None:
    """Drop a staged media op. Does not touch the live corpus."""
    folder, _meta = _load_staged(name, stage_dir)
    _drop_stage(folder)
