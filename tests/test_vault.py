"""Unit tests for the Evidence Vault and Verification Gate. Synthetic data only."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Dict, Tuple

from case_audit import vault
from case_audit.verify_gate import normalize_for_match, verify_quote

CONTRACT = "Договор поставки между ООО «Альфа» и ООО «Бета» на сумму 10 000 000 рублей."


def _fts5_available() -> bool:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def snapshot(root: Path) -> Dict[str, Tuple[int, int]]:
    out: Dict[str, Tuple[int, int]] = {}
    for p in root.rglob("*"):
        if p.is_file() and not p.is_symlink():
            st = p.stat()
            out[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns)
    return out


@unittest.skipUnless(_fts5_available(), "SQLite built without FTS5")
class VaultTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="vault_test_"))
        self.root = self._tmp / "raw"
        self.root.mkdir()
        (self.root / "docs").mkdir()
        (self.root / "work").mkdir()
        (self.root / "docs" / "contract.txt").write_text(CONTRACT, encoding="utf-8")
        (self.root / "docs" / "contract (1).txt").write_text(CONTRACT, encoding="utf-8")  # duplicate
        (self.root / "notes.md").write_text("# Заметка\nПлатёж получен 15.03.2023 по реквизитам договора.\n", encoding="utf-8")
        (self.root / "legacy.txt").write_bytes("Письмо в кодировке Windows-1251 без BOM".encode("cp1251"))
        (self.root / "page.html").write_text("<html><head><title>x</title></head><body><p>Акт сверки</p>"
                                             "<script>hidden()</script></body></html>", encoding="utf-8")
        (self.root / "data.xml").write_text("<r><item id='7'>Счёт выставлен</item></r>", encoding="utf-8")
        (self.root / "scan.png").write_bytes(b"\x89PNG fake image bytes")
        (self.root / "bundle.zip").write_bytes(b"PK fake archive bytes")
        (self.root / "empty.txt").write_text("", encoding="utf-8")
        (self.root / "work" / "secret.txt").write_text("must be excluded", encoding="utf-8")
        os.symlink(self.root / "notes.md", self.root / "link.md")
        self.db = self._tmp / "out" / "index.db"
        self.before = snapshot(self.root)
        self.summary = vault.build_index(self.root, self.db, exclude_top_dirs=["work"])

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def rows(self, sql: str, *args: object) -> list[tuple[object, ...]]:
        conn = vault.open_readonly(self.db)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()


class TestIndexing(VaultTestCase):
    def test_raw_data_untouched(self) -> None:
        self.assertEqual(snapshot(self.root), self.before)
        self.assertFalse(any(p.suffix == ".db" for p in self.root.rglob("*")))

    def test_excluded_dir_and_symlink_skipped(self) -> None:
        paths = {r[0] for r in self.rows("SELECT rel_path FROM files")}
        self.assertNotIn("work/secret.txt", paths)
        self.assertNotIn("link.md", paths)
        self.assertEqual(self.summary["walk_errors"], [])

    def test_dedup_prefers_original_over_copy(self) -> None:
        dup = self.rows("SELECT rel_path, duplicate_of_id FROM files WHERE is_duplicate = 1")
        self.assertEqual([d[0] for d in dup], ["docs/contract (1).txt"])
        canon = self.rows("SELECT rel_path FROM files WHERE id = ?", dup[0][1])
        self.assertEqual(canon[0][0], "docs/contract.txt")
        self.assertEqual(self.summary["duplicate_files"], 1)
        self.assertEqual(self.summary["total_files"], self.summary["unique_files"] + 1)

    def test_groups_text_scan_archive(self) -> None:
        g = dict(self.rows("SELECT rel_path, file_group FROM files"))
        self.assertEqual(g["scan.png"], "scan")
        self.assertEqual(g["bundle.zip"], "archive")
        self.assertEqual(g["docs/contract.txt"], "text")
        status = dict(self.rows("SELECT rel_path, parse_status FROM files"))
        self.assertEqual(status["scan.png"], "scan_no_text")
        self.assertEqual(status["bundle.zip"], "skipped_archive")
        self.assertEqual(status["empty.txt"], "empty")
        self.assertEqual(status["docs/contract (1).txt"], "skipped_dup")

    def test_pdf_without_parser_is_flagged_not_dropped(self) -> None:
        (self.root / "x.pdf").write_bytes(b"%PDF-1.4 not really")
        summary = vault.build_index(self.root, self.db, exclude_top_dirs=["work"])
        status = dict(self.rows("SELECT rel_path, parse_status FROM files"))
        self.assertIn(status["x.pdf"], {"extractor_missing", "error"})
        self.assertGreaterEqual(summary["total_files"], 1)

    def test_db_inside_root_rejected(self) -> None:
        with self.assertRaises(ValueError):
            vault.build_index(self.root, self.root / "index.db")
        self.assertFalse((self.root / "index.db").exists())

    def test_non_utf8_xml_html_extraction(self) -> None:
        hits = {h["rel_path"] for h in vault.search(self.db, "Windows")}
        self.assertIn("legacy.txt", hits)
        self.assertIn("data.xml", {h["rel_path"] for h in vault.search(self.db, "Счёт выставлен")})
        html_hits = vault.search(self.db, "сверки")
        self.assertEqual([h["rel_path"] for h in html_hits], ["page.html"])
        self.assertEqual(vault.search(self.db, "hidden"), [])


class TestSearch(VaultTestCase):
    def test_fts_finds_cyrillic_case_insensitive(self) -> None:
        hits = vault.search(self.db, "ПОСТАВКИ")
        self.assertEqual([h["rel_path"] for h in hits], ["docs/contract.txt"])

    def test_fts_syntax_is_neutralised(self) -> None:
        for q in ('"', "договор AND", "NEAR(", "a*", "-", ""):
            vault.search(self.db, q)  # must not raise

    def test_fts_query_builder(self) -> None:
        self.assertEqual(vault.fts_query('a" OR b'), '"a" "OR" "b"')


class TestVerificationGate(VaultTestCase):
    def test_exact_and_normalised_quote_verified(self) -> None:
        r = verify_quote(self.db, "договор  ПОСТАВКИ между ооо «альфа»", "docs/contract.txt")
        self.assertEqual((r.status, r.page_num), ("verified", 1))

    def test_duplicate_path_resolves_to_canonical(self) -> None:
        r = verify_quote(self.db, "на сумму 10 000 000 рублей", "docs/contract (1).txt")
        self.assertEqual(r.status, "verified")

    def test_fabricated_quote_rejected(self) -> None:
        r = verify_quote(self.db, "на сумму 99 000 000 рублей", "docs/contract.txt")
        self.assertEqual(r.status, "not_found")

    def test_wrong_page_rejected(self) -> None:
        r = verify_quote(self.db, "на сумму 10 000 000 рублей", "docs/contract.txt", page_num=2)
        self.assertEqual(r.status, "not_found")

    def test_unknown_file_short_quote_and_scan(self) -> None:
        self.assertEqual(verify_quote(self.db, "любая достаточно длинная цитата", "nope.txt").status, "file_unknown")
        self.assertEqual(verify_quote(self.db, "сумму", "docs/contract.txt").status, "too_short")
        self.assertEqual(verify_quote(self.db, "любая достаточно длинная цитата", "scan.png").status,
                         "unverifiable_scan")

    def test_normalize(self) -> None:
        self.assertEqual(normalize_for_match("Счёт\u00a0 №\n5"), "счет no 5")


class TestPureHelpers(unittest.TestCase):
    def test_chunk_lines(self) -> None:
        pages = vault.chunk_lines("\n".join(str(i) for i in range(1, 6)), size=2)
        self.assertEqual([p[1] for p in pages], ["lines 1-2", "lines 3-4", "lines 5-5"])

    def test_source_kind_rules(self) -> None:
        rules = [(re.compile(r"^dumps/"), "text_dump")]
        self.assertEqual(vault.classify_source_kind("dumps/a.txt", rules), "text_dump")
        self.assertEqual(vault.classify_source_kind("a.txt", rules), "case_doc")

    def test_group_of(self) -> None:
        self.assertEqual([vault.group_of(c) for c in ("pdf_text", "pdf_scan", "image", "archive", "x")],
                         ["text", "scan", "scan", "archive", "other"])

    def test_sha256_known_vector(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "abc.bin"
            p.write_bytes(b"abc")
            self.assertEqual(vault.sha256_file(p),
                             "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")


if __name__ == "__main__":
    unittest.main()
