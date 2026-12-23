#!/usr/bin/env bash
# Local CI for Capstop (T3-11). No push, no registry login, no hosted CI.
# Runs lint, a lockfile check, tests, and a local image build.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export PYTHONDONTWRITEBYTECODE=1

docker() {
  if [ -S /var/run/docker.sock ] && [ -w /var/run/docker.sock ]; then
    command docker "$@"
  else
    sg docker -c "command docker $*"
  fi
}

echo "== lint (ruff) =="
if command -v ruff >/dev/null 2>&1; then
  ruff check capstop tests
  ruff format --check capstop tests
elif command -v uv >/dev/null 2>&1; then
  uvx ruff check capstop tests
  uvx ruff format --check capstop tests
else
  echo "ci-local: ruff not found; install ruff or uv" >&2
  exit 1
fi

echo "== lockcheck =="
if ! command -v uv >/dev/null 2>&1; then
  echo "ci-local: uv is required for the lock check" >&2
  exit 1
fi
tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
uv pip compile requirements.in --universal --python-version 3.11 --generate-hashes -o "$tmp"
diff -u requirements.lock "$tmp"

echo "== tests =="
if command -v pytest >/dev/null 2>&1; then
  pytest -q
elif [ -x /workspace/ai-spend-guard-venv/bin/pytest ]; then
  /workspace/ai-spend-guard-venv/bin/pytest -q
else
  echo "ci-local: pytest not found" >&2
  exit 1
fi

echo "== docker build (deploy/Dockerfile) =="
docker build -t capstop:s3 .
echo "ci-local: ok"
