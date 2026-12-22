#!/usr/bin/env bash
# Smoke-test the built wheel in a fresh virtual environment, not the project one.
# Usage: bash .github/scripts/check-wheel.sh DIST_DIR
set -euo pipefail

dist=${1:?usage: check-wheel.sh DIST_DIR}

wheels=("$dist"/*.whl)
if [ "${#wheels[@]}" -ne 1 ] || [ ! -f "${wheels[0]}" ]; then
  echo "expected exactly one wheel in $dist" >&2
  exit 1
fi
wheel=${wheels[0]}

venv="$(mktemp -d)/venv"
uv venv --quiet "$venv"

# The wheel must carry its package data.
"$venv/bin/python" -I - "$wheel" <<'PY'
import sys
import zipfile

names = set(zipfile.ZipFile(sys.argv[1]).namelist())
required = ("fx_tick_fetch/instruments.json", "fx_tick_fetch/py.typed")
missing = [name for name in required if name not in names]
if missing:
    sys.exit(f"wheel is missing: {', '.join(missing)}")
PY

uv pip install --quiet --python "$venv/bin/python" "$wheel"
"$venv/bin/fx-tick-fetch" --version
"$venv/bin/fx-tick-fetch" --help > /dev/null
echo "wheel ok: $(basename "$wheel")"
