"""Evidence Vault (Layer 1): read-only archive indexer -> SQLite + FTS5.

Guarantees:
  * Raw files are only ever opened with mode ``rb`` or ``lstat``-ed; symlinks are
    skipped; the index DB may not live inside the archive root.
  * Duplicates are collapsed by ``(size, SHA-256)``; every duplicate path is kept
    and points to its canonical row.
  * Files are split into groups: ``text`` (extractable text), ``scan`` (image or
    PDF without a text layer: needs OCR), ``archive`` (not unpacked), ``other``.
  * Stdlib-only for txt/md/xml/html. PDF/DOCX/XLSX need optional extras
    (``pip install .[parsers]``); when missing the file is marked
    ``extractor_missing`` instead of being silently dropped.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import re
import sqlite3
import unicodedata
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Pattern, Sequence, Tuple
from urllib.parse import quote

IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".heic", ".tiff", ".tif", ".bmp", ".webp"})
ARCHIVE_EXTS = frozenset({".zip", ".rar", ".7z", ".tar", ".gz", ".bz2"})
PLAIN_EXTS = frozenset({".txt", ".md"})
XML_EXTS = frozenset({".xml"})
HTML_EXTS = frozenset({".htm", ".html"})

HASH_CHUNK_SIZE = 1024 * 1024
SCAN_CHAR_THRESHOLD = 40  # avg chars/page below this => treated as a scan
TEXT_CHUNK_LINES = 150
COPY_SUFFIX_RE = re.compile(r"(\(\d+\)|копия|copy)\b", re.IGNORECASE)

Page = Tuple[int, str, str]  # (page_num, label, text)
SourceRule = Tuple[Pattern[str], str]  # (regex on relative path, source_kind)

SCHEMA = """
CREATE TABLE files (
    id INTEGER PRIMARY KEY,
    rel_path TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    ext TEXT NOT NULL,
    top_dir TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    mtime_iso TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    is_duplicate INTEGER NOT NULL DEFAULT 0,
    duplicate_of_id INTEGER REFERENCES files(id),
    file_group TEXT NOT NULL,
    file_category TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    page_count INTEGER,
    total_chars INTEGER,
    parse_status TEXT NOT NULL,
    parse_error TEXT
);
CREATE INDEX idx_files_sha ON files(sha256);
CREATE INDEX idx_files_group ON files(file_group);
CREATE INDEX idx_files_dup ON files(is_duplicate);
CREATE TABLE pages (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id),
    page_num INTEGER NOT NULL,
    page_label TEXT NOT NULL,
    char_count INTEGER NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX idx_pages_file ON pages(file_id, page_num);
CREATE VIRTUAL TABLE pages_fts USING fts5(
    page_id UNINDEXED, file_id UNINDEXED, rel_path, page_label, text, tokenize='unicode61'
);
"""


class ExtractorUnavailable(RuntimeError):
    """Optional parser dependency is not installed."""


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(HASH_CHUNK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()


def decode_text_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1251", "cp866"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def chunk_lines(text: str, size: int = TEXT_CHUNK_LINES) -> List[Page]:
    lines = text.splitlines()
    pages: List[Page] = []
    for n, start in enumerate(range(0, len(lines), size), start=1):
        end = min(start + size, len(lines))
        pages.append((n, f"lines {start + 1}-{end}", "\n".join(lines[start:end])))
    return pages


class _HtmlText(HTMLParser):
    _SKIP = {"script", "style", "head"}
    _BREAK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
        super().__init__()
        self._skip = 0
        self._parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BREAK:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag in ("td", "th"):
            self._parts.append(" | ")

    def handle_data(self, data: str) -> None:
        if not self._skip and data.strip():
            self._parts.append(data.strip() + " ")

    def text(self) -> str:
        t = re.sub(r"[ \t]+", " ", "".join(self._parts))
        return re.sub(r"\n{3,}", "\n\n", t).strip()


def html_to_text(raw: str) -> str:
    p = _HtmlText()
    p.feed(raw)
    return nfc(p.text())


def xml_to_text(raw: str) -> str:
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return html_to_text(raw)
    lines: List[str] = []

    def local(tag: str) -> str:
        return tag.split("}", 1)[1] if "}" in tag else tag

    def walk(el: ET.Element) -> None:
        txt = re.sub(r"\s+", " ", (el.text or "").strip())
        attrs = [f"{local(k)}={v.strip()}" for k, v in el.attrib.items() if v and v.strip()]
        if txt or attrs:
            lines.append(local(el.tag) + (f" [{', '.join(attrs)}]" if attrs else "") + (f": {txt}" if txt else ""))
        for child in el:
            walk(child)

    walk(root)
    return nfc("\n".join(lines))


def _optional(module: str, extra: str) -> Any:
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise ExtractorUnavailable(f"{module} not installed (pip install .[{extra}])") from exc


def extract_pdf_pages(path: Path) -> List[Page]:
    fitz = _optional("fitz", "parsers")
    doc = fitz.open(str(path))
    try:
        return [(i + 1, f"p. {i + 1}", nfc(doc[i].get_text("text") or "")) for i in range(len(doc))]
    finally:
        doc.close()


def extract_docx_text(path: Path) -> str:
    docx = _optional("docx", "parsers")
    document = docx.Document(str(path))
    lines = [p.text.strip() for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                lines.append(" | ".join(cells))
    return nfc("\n".join(lines))


def extract_xlsx_pages(path: Path) -> List[Page]:
    openpyxl = _optional("openpyxl", "parsers")
    wb = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
    try:
        pages: List[Page] = []
        for i, name in enumerate(wb.sheetnames, start=1):
            rows = []
            for row in wb[name].iter_rows(values_only=True):
                vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                if vals:
                    rows.append(" | ".join(vals))
            pages.append((i, f"sheet: {nfc(name)}", nfc("\n".join(rows))))
        return pages
    finally:
        wb.close()


def group_of(category: str) -> str:
    return {"text_doc": "text", "pdf_text": "text", "pdf_scan": "scan", "image": "scan", "archive": "archive"}.get(
        category, "other"
    )


@dataclass(frozen=True)
class Extraction:
    category: str
    status: str
    pages: Tuple[Page, ...] = ()
    page_count: Optional[int] = None


def extract(path: Path, ext: str) -> Extraction:
    """Classify a file and extract text pages. Never writes to ``path``."""
    if path.name.startswith("~$"):
        return Extraction("other", "skipped_binary")
    if ext in IMAGE_EXTS:
        return Extraction("image", "scan_no_text")
    if ext in ARCHIVE_EXTS:
        return Extraction("archive", "skipped_archive")
    if ext == ".pdf":
        pages = extract_pdf_pages(path)
        chars = sum(len(t.strip()) for _, _, t in pages)
        if not pages or chars / len(pages) < SCAN_CHAR_THRESHOLD:
            return Extraction("pdf_scan", "scan_no_text", tuple(p for p in pages if p[2].strip()), len(pages))
        return Extraction("pdf_text", "ok", tuple(p for p in pages if p[2].strip()), len(pages))
    if ext == ".xlsx":
        pages = extract_xlsx_pages(path)
        kept = tuple(p for p in pages if p[2].strip())
        return Extraction("text_doc", "ok" if kept else "empty", kept, len(pages))
    single: Optional[str] = None
    label = "p. 1"
    if ext == ".docx":
        single = extract_docx_text(path)
    elif ext in PLAIN_EXTS:
        text = nfc(decode_text_bytes(path.read_bytes()))
        pages_list = chunk_lines(text)
        kept = tuple(p for p in pages_list if p[2].strip())
        return Extraction("text_doc", "ok" if kept else "empty", kept, len(pages_list))
    elif ext in XML_EXTS:
        single, label = xml_to_text(decode_text_bytes(path.read_bytes())), "XML"
    elif ext in HTML_EXTS:
        single, label = html_to_text(decode_text_bytes(path.read_bytes())), "HTML"
    if single is None:
        return Extraction("other", "skipped_binary")
    if single.strip():
        return Extraction("text_doc", "ok", ((1, label, single),), 1)
    return Extraction("text_doc", "empty", (), 1)


# --------------------------------------------------------------------------- #
# Walking and deduplication
# --------------------------------------------------------------------------- #
@dataclass
class FileRecord:
    abs_path: Path
    rel_path: str
    filename: str
    ext: str
    top_dir: str
    size_bytes: int
    mtime_iso: str
    sha256: str
    source_kind: str


def classify_source_kind(rel_path: str, rules: Sequence[SourceRule] = ()) -> str:
    for pattern, kind in rules:
        if pattern.search(rel_path):
            return kind
    return "case_doc"


def canonical_sort_key(rec: FileRecord, kind_order: Sequence[str] = ("case_doc",)) -> Tuple[int, int, int, str]:
    rank = kind_order.index(rec.source_kind) if rec.source_kind in kind_order else len(kind_order)
    has_copy = 1 if COPY_SUFFIX_RE.search(os.path.splitext(rec.filename)[0]) else 0
    return (rank, has_copy, len(rec.rel_path), rec.rel_path)


def walk_archive(
    root: Path, exclude_top_dirs: Sequence[str] = (), rules: Sequence[SourceRule] = ()
) -> Tuple[List[FileRecord], List[str]]:
    """Read-only traversal; returns ``(records, errors)``. Symlinks are skipped."""
    records: List[FileRecord] = []
    errors: List[str] = []
    root_s = str(root)
    for dirpath, dirnames, filenames in os.walk(root_s, followlinks=False):
        if dirpath == root_s:
            dirnames[:] = [d for d in dirnames if d not in exclude_top_dirs]
        dirnames[:] = sorted(d for d in dirnames if not os.path.islink(os.path.join(dirpath, d)))
        for fname in sorted(filenames):
            abs_p = Path(dirpath) / fname
            if abs_p.is_symlink():
                continue
            rel = nfc(os.path.relpath(abs_p, root_s).replace(os.sep, "/"))
            try:
                st = os.lstat(abs_p)
                digest = sha256_file(abs_p)
            except OSError as exc:
                errors.append(f"{rel}: {type(exc).__name__}: {exc.strerror or exc}")
                continue
            parts = rel.split("/")
            mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(timespec="seconds")
            records.append(
                FileRecord(abs_p, rel, nfc(fname), os.path.splitext(fname)[1].lower(),
                           parts[0] if len(parts) > 1 else "<root>", int(st.st_size), mtime, digest,
                           classify_source_kind(rel, rules))
            )
    return records, errors


def dedup_groups(records: Sequence[FileRecord]) -> List[List[FileRecord]]:
    """Groups by ``(size, sha256)``; each group sorted canonical-first."""
    buckets: Dict[Tuple[int, str], List[FileRecord]] = defaultdict(list)
    for r in records:
        buckets[(r.size_bytes, r.sha256)].append(r)
    groups = [sorted(g, key=canonical_sort_key) for g in buckets.values()]
    return sorted(groups, key=lambda g: canonical_sort_key(g[0]))


# --------------------------------------------------------------------------- #
# Indexing
# --------------------------------------------------------------------------- #
def _insert_file(conn: sqlite3.Connection, r: FileRecord, category: str, status: str, dup_of: Optional[int],
                 page_count: Optional[int], total_chars: Optional[int], error: Optional[str]) -> int:
    cur = conn.execute(
        "INSERT INTO files (rel_path, filename, ext, top_dir, size_bytes, mtime_iso, sha256, is_duplicate,"
        " duplicate_of_id, file_group, file_category, source_kind, page_count, total_chars, parse_status, parse_error)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (r.rel_path, r.filename, r.ext, r.top_dir, r.size_bytes, r.mtime_iso, r.sha256,
         1 if dup_of else 0, dup_of, group_of(category), category, r.source_kind, page_count, total_chars,
         status, error),
    )
    return int(cur.lastrowid or 0)


def _insert_page(conn: sqlite3.Connection, file_id: int, rel_path: str, page: Page) -> int:
    num, label, text = page
    text = nfc(text)
    chars = len(text.strip())
    cur = conn.execute(
        "INSERT INTO pages (file_id, page_num, page_label, char_count, text) VALUES (?,?,?,?,?)",
        (file_id, num, label, chars, text),
    )
    conn.execute(
        "INSERT INTO pages_fts (page_id, file_id, rel_path, page_label, text) VALUES (?,?,?,?,?)",
        (cur.lastrowid, file_id, rel_path, label, text),
    )
    return chars


def build_index(
    root: Path,
    db_path: Path,
    exclude_top_dirs: Sequence[str] = (),
    rules: Sequence[SourceRule] = (),
) -> Dict[str, Any]:
    """Index ``root`` (read-only) into a fresh SQLite DB at ``db_path``; returns a summary."""
    root = root.resolve()
    db_path = db_path.resolve()
    if db_path == root or root in db_path.parents:
        raise ValueError("db_path must be outside the archive root (raw data stays read-only)")
    if not root.is_dir():
        raise ValueError(f"archive root is not a directory: {root}")

    records, walk_errors = walk_archive(root, exclude_top_dirs, rules)
    groups = dedup_groups(records)

    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_name(db_path.name + ".tmp")
    if tmp.exists():
        tmp.unlink()
    conn = sqlite3.connect(str(tmp))
    by_group: Dict[str, int] = defaultdict(int)
    by_status: Dict[str, int] = defaultdict(int)
    try:
        conn.executescript("PRAGMA foreign_keys = ON;" + SCHEMA)
        for group in groups:
            canon, dups = group[0], group[1:]
            error: Optional[str] = None
            try:
                ex = extract(canon.abs_path, canon.ext)
            except ExtractorUnavailable as exc:
                ex, error = Extraction("other", "extractor_missing"), str(exc)
            except Exception as exc:  # noqa: BLE001 - recorded in parse_error, never swallowed
                ex, error = Extraction("other", "error"), f"{type(exc).__name__}: {str(exc)[:300]}"
            fid = _insert_file(conn, canon, ex.category, ex.status, None, ex.page_count, None, error)
            total = sum(_insert_page(conn, fid, canon.rel_path, pg) for pg in ex.pages)
            conn.execute("UPDATE files SET total_chars = ? WHERE id = ?", (total, fid))
            by_group[group_of(ex.category)] += 1
            by_status[ex.status] += 1
            for d in dups:
                _insert_file(conn, d, ex.category, "skipped_dup", fid, None, None, None)
        conn.commit()
    finally:
        conn.close()
    os.replace(tmp, db_path)

    ro = open_readonly(db_path)
    try:
        total_files = int(ro.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        dup_files = int(ro.execute("SELECT COUNT(*) FROM files WHERE is_duplicate = 1").fetchone()[0])
        pages = int(ro.execute("SELECT COUNT(*) FROM pages").fetchone()[0])
    finally:
        ro.close()
    return {
        "total_files": total_files,
        "unique_files": total_files - dup_files,
        "duplicate_files": dup_files,
        "pages_indexed": pages,
        "unique_by_group": dict(by_group),
        "unique_by_status": dict(by_status),
        "walk_errors": walk_errors,
    }


def open_readonly(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{quote(str(db_path))}?mode=ro", uri=True)


def fts_query(user_query: str) -> str:
    """Neutralise FTS5 syntax: every word becomes a quoted AND-ed token."""
    tokens = re.findall(r"\w+", user_query, re.UNICODE)
    return " ".join(f'"{t}"' for t in tokens)


def search(db_path: Path, query: str, limit: int = 20) -> List[Dict[str, Any]]:
    q = fts_query(query)
    if not q:
        return []
    conn = open_readonly(db_path)
    try:
        rows = conn.execute(
            "SELECT rel_path, page_label, snippet(pages_fts, 4, '[', ']', '...', 12), page_id"
            " FROM pages_fts WHERE pages_fts MATCH ? ORDER BY rank LIMIT ?",
            (q, limit),
        ).fetchall()
    finally:
        conn.close()
    return [{"rel_path": r[0], "page_label": r[1], "snippet": r[2], "page_id": r[3]} for r in rows]


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    import json
    import sys

    ap = argparse.ArgumentParser(description="Read-only archive indexer -> SQLite + FTS5")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("index", help="build the index")
    b.add_argument("root", type=Path)
    b.add_argument("--db", type=Path, required=True)
    b.add_argument("--exclude", action="append", default=[], help="top-level dir name to skip")
    s = sub.add_parser("search", help="full-text search")
    s.add_argument("db", type=Path)
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=20)
    args = ap.parse_args(argv)
    if args.cmd == "index":
        out: Any = build_index(args.root, args.db, args.exclude)
    else:
        out = search(args.db, args.query, args.limit)
    sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
