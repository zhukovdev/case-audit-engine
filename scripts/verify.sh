#!/usr/bin/env bash
# Gate: ruff -> mypy --strict -> tests. Exit non-zero on the first failure.
set -euo pipefail
cd "$(dirname "$0")/.."

PY="python3"
[ -x .venv/bin/python ] && PY=".venv/bin/python"
export PYTHONPATH="src${PYTHONPATH:+:$PYTHONPATH}"

echo "== ruff =="
if "$PY" -m ruff --version >/dev/null 2>&1; then
  "$PY" -m ruff check src tests
else
  echo "WARN: ruff not installed (pip install -e .[dev]); skipped"
fi

echo "== mypy --strict =="
if "$PY" -m mypy --version >/dev/null 2>&1; then
  "$PY" -m mypy --strict src
else
  echo "WARN: mypy not installed; skipped"
fi

echo "== tests =="
if "$PY" -m pytest --version >/dev/null 2>&1; then
  "$PY" -m pytest -q
else
  "$PY" -m unittest discover -s tests -v
fi

echo "== VERIFY OK =="
