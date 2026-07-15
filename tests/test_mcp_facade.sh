#!/usr/bin/env bash
# Self-contained local E2E for the MCP facade (server/mcp_facade.py): boot
# uvicorn with test tokens + a temp sqlite db, connect via a real fastmcp
# Client over streamable-http (tests/test_mcp_facade.py), exercise
# list-tools + send/inbox/dm/say/whoami/agents + the (agent, session)
# identity guard. No network, no Docker.
#
# Requires fastmcp installed (see requirements.txt) — uses .venv/bin/python3
# if present, else falls back to python3 on PATH.
set -uo pipefail
cd "$(dirname "$0")/.."
REPO="$(pwd)"
PORT=8780
PY="$REPO/.venv/bin/python3"
[ -x "$PY" ] || PY="$HOME/workspace/agenthub/.venv/bin/python3"
[ -x "$PY" ] || PY="python3"

export AGENTHUB_DB_PATH="$(mktemp -u /tmp/agenthub-mcp-test-XXXX.db)"
export AGENTHUB_TOKEN_ALICE="tok-alice-test"
export AGENTHUB_TOKEN_BOB="tok-bob-test"
export AGENTHUB_IDENTITY_ALICE="alice@example.com"
export AGENTHUB_IDENTITY_BOB="bob@example.com"

fail() { echo "FAIL: $*"; cleanup; exit 1; }
cleanup() { [ -n "${SRV:-}" ] && kill "$SRV" 2>/dev/null; rm -f "$AGENTHUB_DB_PATH"*; }
trap cleanup EXIT

"$PY" -m uvicorn server.app:app --host 127.0.0.1 --port $PORT >/tmp/agenthub-mcp-test.log 2>&1 &
SRV=$!
for i in $(seq 1 30); do curl -sf "http://127.0.0.1:$PORT/health" >/dev/null && break; sleep 0.3; done
curl -sf "http://127.0.0.1:$PORT/health" >/dev/null || fail "server did not start (see /tmp/agenthub-mcp-test.log)"

AGENTHUB_MCP_URL="http://127.0.0.1:$PORT/mcp/" \
AGENTHUB_TOKEN_A="$AGENTHUB_TOKEN_ALICE" \
AGENTHUB_TOKEN_B="$AGENTHUB_TOKEN_BOB" \
"$PY" "$REPO/tests/test_mcp_facade.py" || fail "python MCP client checks failed (see output above)"

echo
echo "ALL MCP FACADE CHECKS PASSED"
