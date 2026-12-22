"""Verification Gate (Layer 2): a quote is accepted only if it exists in the vault.

A claim of the form "document X, page N says «...»" is checked against the
indexed text of that document. Scans without a text layer cannot be verified
automatically and are reported as ``unverifiable_scan`` (needs OCR + human check).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from case_audit.vault import nfc, open_readonly

MIN_QUOTE_CHARS = 12


def normalize_for_match(s: str) -> str:
    s = nfc(s).replace("\u00ad", "").replace("\u00a0", " ")
    s = unicodedata.normalize("NFKC", s).casefold().replace("ё", "е")
    return re.sub(r"\s+", " ", s).strip()


@dataclass(frozen=True)
class QuoteCheck:
    status: str  # verified | not_found | file_unknown | unverifiable_scan | too_short
    rel_path: str
    page_num: Optional[int] = None


def verify_quote(db_path: Path, quote_text: str, rel_path: str, page_num: Optional[int] = None) -> QuoteCheck:
    needle = normalize_for_match(quote_text)
    if len(needle) < MIN_QUOTE_CHARS:
        return QuoteCheck("too_short", rel_path)
    conn = open_readonly(db_path)
    try:
        row = conn.execute(
            "SELECT id, duplicate_of_id, file_group FROM files WHERE rel_path = ?", (nfc(rel_path),)
        ).fetchone()
        if row is None:
            return QuoteCheck("file_unknown", rel_path)
        file_id = int(row[1] or row[0])  # duplicates resolve to their canonical file
        sql = "SELECT page_num, text FROM pages WHERE file_id = ?"
        params: tuple[object, ...] = (file_id,)
        if page_num is not None:
            sql += " AND page_num = ?"
            params += (page_num,)
        pages = conn.execute(sql + " ORDER BY page_num", params).fetchall()
        group = str(conn.execute("SELECT file_group FROM files WHERE id = ?", (file_id,)).fetchone()[0])
    finally:
        conn.close()
    for num, text in pages:
        if needle in normalize_for_match(str(text)):
            return QuoteCheck("verified", rel_path, int(num))
    if group == "scan" and not pages:
        return QuoteCheck("unverifiable_scan", rel_path, page_num)
    return QuoteCheck("not_found", rel_path, page_num)
