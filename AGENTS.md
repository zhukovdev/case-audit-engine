# AGENTS.md: rules for agents working in this repository

## Data safety
1. This repo is public-grade: it holds code, reference tables and SYNTHETIC examples only.
   Never add real names, tax/registration IDs, addresses, cadastral numbers, case numbers,
   bank accounts, real amounts, or any file from a real case. Use `examples/synthetic_case.json` style data.
2. Raw case data is READ-ONLY. Never write, move, rename or "fix" files under a raw archive.
   The index DB must live outside the archive root (`build_index` enforces it).
3. `*.db`, `.env`, `data/raw/`, `work/` are git-ignored. Do not force-add them.

## No mental arithmetic
4. Every number in an answer (interest, indexation, balances, deadlines, day counts)
   must come from `case_audit.legal_math` output. LLM arithmetic is forbidden.
5. Money is `Decimal` only. No `float` anywhere; configs carry decimal strings.
6. Case parameters live in JSON configs, never in code. Rate tables live in `data/rates/`
   and must be re-checked against the primary source (CBR, Rosstat) before legal use.

## Citations
7. Any quote attributed to a document must pass `verify_gate.verify_quote`
   (`verified`). `not_found`, `too_short`, `unverifiable_scan` = do not cite as fact.
8. Scans (no text layer) need OCR plus human confirmation before they support a claim.

## Engineering
9. Change behaviour only with a test. New math rule = a hand-computed expected value in a test.
10. No bare `except`, no swallowed errors; record failures in structured output.
11. Keep diffs small and atomic; do not add UI or network calls to the core.
12. `scripts/verify.sh` must be green (ruff, mypy --strict, tests) before any commit.
13. Before publishing: grep the tree for real-case residue (surnames, 10-12 digit IDs, case numbers).
