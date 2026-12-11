#!/usr/bin/env bash
# Full verification of a ref (default: update/dashboard), integration included.
# Self-contained: own worktree, own Qdrant + Postgres containers, own ports.
# Usage (repo root):  REF=update/dashboard bash scripts/verify/verify.sh
# Note: `make install` below is an UNLOCKED install (uv pip install -e), so versions can
# drift from uv.lock; the image smoke (smoke.sh) is what proves the shipped dependency set.
set -euo pipefail

REPO="${REPO:-$(git rev-parse --show-toplevel)}"   # a checkout that has REF
REF="${REF:-update/dashboard}"
WT="${WT:-/tmp/syn-verify-wt}"                   # fresh detached worktree
QPORT="${QPORT:-36333}"                          # throwaway Qdrant (HTTP)
PPORT="${PPORT:-35432}"                          # throwaway Postgres
E2E_PORT="${E2E_PORT:-34173}"                    # Playwright's vite preview
SECONDS=0

teardown() {
  echo "== teardown =="
  docker stop syn-verify-qdrant syn-verify-pg >/dev/null 2>&1 || true
  docker rm   syn-verify-qdrant syn-verify-pg >/dev/null 2>&1 || true
  git -C "$REPO" worktree remove --force "$WT" >/dev/null 2>&1 || true
  echo "elapsed: $((SECONDS / 60))m$((SECONDS % 60))s"
}
trap teardown EXIT

echo "== worktree at $REF =="
git -C "$REPO" worktree add --detach "$WT" "$REF"
git -C "$WT" log --oneline -1

echo "== throwaway services =="
docker run -d --name syn-verify-qdrant -p 127.0.0.1:${QPORT}:6333 qdrant/qdrant:v1.17.1
docker run -d --name syn-verify-pg -p 127.0.0.1:${PPORT}:5432 \
  -e POSTGRES_DB=context_engine -e POSTGRES_USER=context_engine -e POSTGRES_PASSWORD=context_engine \
  postgres:16-alpine
until curl -sf "http://localhost:${QPORT}/readyz" >/dev/null; do sleep 1; done
until docker exec syn-verify-pg pg_isready -U context_engine -d context_engine >/dev/null 2>&1; do sleep 1; done

echo "== install =="
cd "$WT"
make install                                     # uv venv + uv pip install -e ".[dev]"

echo "== make check (lint, mypy, pytest incl. integration, web typecheck/lint/vitest/build) =="
export SYNATYX_IT_QDRANT_URL="http://localhost:${QPORT}"
export SYNATYX_IT_DATABASE_URL="postgresql://context_engine:context_engine@localhost:${PPORT}/context_engine"
make check

echo "== integration tests alone =="
.venv/bin/python3 -m pytest tests/integration -q

echo "== web e2e (Playwright) =="
cd web
npx playwright install chromium                  # no-op when already installed
E2E_PORT="$E2E_PORT" npx playwright test
echo "== ALL GREEN =="
