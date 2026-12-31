#!/bin/sh
# Run the backend's ruff from its virtualenv, without needing it activated.
# backend/ruff.toml rejects any version other than the pinned one.
cd "$(dirname "$0")/../backend" || exit 1

for ruff in .venv/bin/ruff .venv/Scripts/ruff.exe venv/bin/ruff venv/Scripts/ruff.exe ruff; do
  # Running it skips a virtualenv made for another OS.
  if "$ruff" --version >/dev/null 2>&1; then
    exec "$ruff" "$@"
  fi
done

echo "ruff not found. In backend/, create a virtualenv and run: pip install -r requirements-dev.txt" >&2
exit 1