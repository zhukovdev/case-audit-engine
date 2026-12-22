# case-audit-engine

Technical core for auditing a document-heavy legal case: index raw evidence, gate every
citation, and compute claims deterministically. Python 3.9+, stdlib-only core, no UI yet.
The repository contains no real case data; the demo case is fully fictional.

## Architecture

```
Layer 1  Evidence Vault        read-only archive -> SQLite + FTS5            src/case_audit/vault.py
Layer 2  Verification Gate     quote must exist in the vault, else rejected  src/case_audit/verify_gate.py
Layer 3  Legal Math Core       Decimal, JSON-configured, no LLM arithmetic   src/case_audit/legal_math.py
Layer 4  Next.js UI            planned, not implemented
```

### Layer 1: Evidence Vault
- Walk is read-only (`rb` / `lstat`), symlinks skipped, top-level dirs excludable; the DB must be outside the root.
- Dedup by `(size, SHA-256)`; all duplicate paths are kept and linked to a canonical row (originals preferred over `(1)`/`copy` names).
- Files are grouped into `text`, `scan` (images, PDFs without a text layer: need OCR), `archive` (not unpacked), `other`.
- Text pages go to `pages` and the `pages_fts` FTS5 index (unicode61, case-insensitive Cyrillic). User queries are sanitised into quoted tokens.
- txt/md/xml/html are stdlib. PDF/DOCX/XLSX need `pip install .[parsers]`; a missing parser yields `parse_status=extractor_missing`, never a silent skip.

### Layer 2: Verification Gate
`verify_quote(db, quote, rel_path, page_num)` normalises (NFC, case, `ё`/`е`, whitespace) and returns
`verified | not_found | file_unknown | too_short | unverifiable_scan`. Only `verified` may be cited.

### Layer 3: Legal Math Core
- **Art. 395 Civil Code**: payment on day P keeps the old principal through P, the reduced one applies from P+1; sub-periods split on key-rate changes, P+1 and 365/366 year changes; each rounded to 0.01 (`ROUND_HALF_UP`).
- **Art. 183 APK RF**: chained annual CPI factor, current year from a forecast, optionally pro-rated by days. An estimate: statutory indexation uses the monthly series.
- **Writ deadlines**: term from entry into force or last return; states `expired | urgent | active`; expired writs are excluded from scenarios and reported separately.
- **Scenarios**: settlement discounts, principal only, principal + 395 inside the limitation window, extended period (flagged as limitation risk), maximum with deferred indexation, plus sensitivity across payment-reconciliation modes.
- All case inputs come from JSON (`examples/synthetic_case.json`); reference tables are in `data/rates/` and must be verified against CBR / Rosstat before legal use.

## Usage

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'    # add ,parsers for PDF/DOCX/XLSX
export PYTHONPATH=src

python3 -m case_audit.legal_math examples/synthetic_case.json                # Markdown report
python3 -m case_audit.legal_math examples/synthetic_case.json --format json

python3 -m case_audit.vault index /path/to/raw_archive --db /path/outside/index.db --exclude work
python3 -m case_audit.vault search /path/outside/index.db "поставки"

./scripts/verify.sh        # ruff, mypy --strict, tests
```

## Layout

```
src/case_audit/{vault,verify_gate,legal_math}.py
data/rates/{cbr_key_rate,rosstat_cpi}.json
examples/synthetic_case.json
tests/  scripts/verify.sh  AGENTS.md
```

## Limits
Not legal advice. Limitation periods, writ terms and indexation rules are modelled in simplified form
and must be confirmed by a lawyer against current law and case-specific facts.
