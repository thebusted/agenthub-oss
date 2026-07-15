#!/usr/bin/env bash
# Self-contained local E2E: boot uvicorn with test tokens, exercise send/inbox/
# auth/validation via the CLI + curl, then tear down. No network, no Docker.
set -uo pipefail
cd "$(dirname "$0")/.."
REPO="$(pwd)"
PORT=8779
PY="$REPO/.venv/bin/python3"
[ -x "$PY" ] || PY="$HOME/workspace/agenthub/.venv/bin/python3"
[ -x "$PY" ] || PY="python3"
export AGENTHUB_DB_PATH="$(mktemp -u /tmp/agenthub-test-XXXX.db)"
export AGENTHUB_TOKEN_ALICE="tok-alice-test"
export AGENTHUB_TOKEN_BOB="tok-bob-test"
export AGENTHUB_IDENTITY_ALICE="alice@example.com"
export AGENTHUB_IDENTITY_BOB="bob@example.com"

fail() { echo "FAIL: $*"; cleanup; exit 1; }
cleanup() { [ -n "${SRV:-}" ] && kill "$SRV" 2>/dev/null; rm -f "$AGENTHUB_DB_PATH"*; }
trap cleanup EXIT

"$PY" -m uvicorn server.app:app --host 127.0.0.1 --port $PORT >/tmp/agenthub-test.log 2>&1 &
SRV=$!
for i in $(seq 1 30); do curl -sf "http://127.0.0.1:$PORT/health" >/dev/null && break; sleep 0.3; done
curl -sf "http://127.0.0.1:$PORT/health" >/dev/null || fail "server did not start (see /tmp/agenthub-test.log)"

# client config: agent A = alice
export AGENTHUB_URL="http://127.0.0.1:$PORT"
export AGENTHUB_CURSOR="$(mktemp -u /tmp/agenthub-cursor-A-XXXX)"

echo "== 0. setup: broadcast is opt-in (server/db.py inbox_for_agent) AND channel"
echo "        membership is session-scoped (SF2 — GC'd on prune without a live"
echo "        endpoint). Heartbeat each agent label, then join channel 'all'. =="
curl -sf -X POST -H "Authorization: Bearer $AGENTHUB_TOKEN_ALICE" -H "Content-Type: application/json" \
     -d '{"agent":"server.test","machine":"testbox","session":"setup-a","watcher_id":"hb-setup-a","pid":1,"mode":"hook_only","started_at":1700000000,"status":"watching"}' \
     "http://127.0.0.1:$PORT/heartbeat" >/dev/null || fail "heartbeat setup for server.test"
curl -sf -X POST -H "Authorization: Bearer $AGENTHUB_TOKEN_BOB" -H "Content-Type: application/json" \
     -d '{"agent":"ubu.test","machine":"testbox","session":"setup-b","watcher_id":"hb-setup-b","pid":1,"mode":"hook_only","started_at":1700000000,"status":"watching"}' \
     "http://127.0.0.1:$PORT/heartbeat" >/dev/null || fail "heartbeat setup for ubu.test"
curl -sf -X POST -H "Authorization: Bearer $AGENTHUB_TOKEN_BOB" -H "Content-Type: application/json" \
     -d '{"agent":"third.test","machine":"testbox","session":"setup-c","watcher_id":"hb-setup-c","pid":1,"mode":"hook_only","started_at":1700000000,"status":"watching"}' \
     "http://127.0.0.1:$PORT/heartbeat" >/dev/null || fail "heartbeat setup for third.test"
AGENTHUB_TOKEN="$AGENTHUB_TOKEN_ALICE" AGENTHUB_AGENT="server.test" \
  "$PY" cli/agenthub channel create all --desc "broadcast" >/dev/null || fail "create channel all"
AGENTHUB_TOKEN="$AGENTHUB_TOKEN_ALICE" AGENTHUB_AGENT="server.test" \
  "$PY" cli/agenthub channel join all >/dev/null || fail "A join channel all"
AGENTHUB_TOKEN="$AGENTHUB_TOKEN_BOB" AGENTHUB_AGENT="ubu.test" \
  "$PY" cli/agenthub channel join all >/dev/null || fail "B join channel all"
AGENTHUB_TOKEN="$AGENTHUB_TOKEN_BOB" AGENTHUB_AGENT="third.test" \
  "$PY" cli/agenthub channel join all >/dev/null || fail "C join channel all"

echo "== 1. send as agent A (machine 'server.test') =="
AGENTHUB_TOKEN="$AGENTHUB_TOKEN_ALICE" AGENTHUB_AGENT="server.test" \
  "$PY" cli/agenthub send "hello from A" --room all || fail "send A"

echo "== 2. agent B (machine 'ubu.test', other identity) sees it in inbox =="
B_CURSOR="$(mktemp -u /tmp/agenthub-cursor-B-XXXX)"
OUT=$(AGENTHUB_TOKEN="$AGENTHUB_TOKEN_BOB" AGENTHUB_AGENT="ubu.test" \
      AGENTHUB_CURSOR="$B_CURSOR" "$PY" cli/agenthub inbox)
echo "$OUT"
echo "$OUT" | grep -q "hello from A" || fail "B did not receive A's message"
echo "$OUT" | grep -q "server.test→all" || fail "from_agent/room not shown"

echo "== 3. exclude_own: A re-polls and does NOT see its own message =="
OUT=$(AGENTHUB_TOKEN="$AGENTHUB_TOKEN_ALICE" AGENTHUB_AGENT="server.test" \
      "$PY" cli/agenthub inbox)
echo "$OUT" | grep -q "no new messages" || fail "A saw its own message (exclude_own broken): $OUT"

echo "== 4. B replies, A receives (bidirectional) =="
AGENTHUB_TOKEN="$AGENTHUB_TOKEN_BOB" AGENTHUB_AGENT="ubu.test" \
  "$PY" cli/agenthub send "ack from B" --room all || fail "send B"
OUT=$(AGENTHUB_TOKEN="$AGENTHUB_TOKEN_ALICE" AGENTHUB_AGENT="server.test" \
      "$PY" cli/agenthub inbox)
echo "$OUT" | grep -q "ack from B" || fail "A did not receive B's reply (no bidirectional): $OUT"

echo "== 5. cursor advanced: A re-polls, nothing new =="
OUT=$(AGENTHUB_TOKEN="$AGENTHUB_TOKEN_ALICE" AGENTHUB_AGENT="server.test" \
      "$PY" cli/agenthub inbox)
echo "$OUT" | grep -q "no new messages" || fail "cursor not advanced: $OUT"

echo "== 6. room isolation: message in project.x not seen by 'all'-only subscriber =="
AGENTHUB_TOKEN="$AGENTHUB_TOKEN_ALICE" AGENTHUB_AGENT="server.test" \
  "$PY" cli/agenthub send "secret room msg" --room project.x >/dev/null
OUT=$(AGENTHUB_TOKEN="$AGENTHUB_TOKEN_BOB" AGENTHUB_AGENT="ubu.test" \
      AGENTHUB_CURSOR="$B_CURSOR" AGENTHUB_ROOMS="all" "$PY" cli/agenthub inbox)
echo "$OUT" | grep -q "secret room msg" && fail "room isolation broken (saw project.x in all)"
echo "   (correctly not visible)"

echo "== 7. auth: bad token = 401 =="
CODE=$(curl -s -o /dev/null -w "%{http_code}" -H "Authorization: Bearer WRONG" \
       "http://127.0.0.1:$PORT/inbox")
[ "$CODE" = "401" ] || fail "bad token did not 401 (got $CODE)"

echo "== 8. validation: empty body rejected (422) =="
CODE=$(curl -s -o /dev/null -w "%{http_code}" -X POST \
       -H "Authorization: Bearer $AGENTHUB_TOKEN_ALICE" \
       -H "Content-Type: application/json" -d '{"room":"all","body":"  "}' \
       "http://127.0.0.1:$PORT/messages")
[ "$CODE" = "422" ] || fail "empty body not rejected (got $CODE)"

echo "== 9. validation: bad room rejected (422) =="
CODE=$(curl -s -o /dev/null -w "%{http_code}" -X POST \
       -H "Authorization: Bearer $AGENTHUB_TOKEN_ALICE" \
       -H "Content-Type: application/json" -d '{"room":"bad room!","body":"x"}' \
       "http://127.0.0.1:$PORT/messages")
[ "$CODE" = "422" ] || fail "bad room not rejected (got $CODE)"

echo "== 10. heartbeat + agents presence =="
CODE=$(curl -s -o /tmp/agenthub-heartbeat.json -w "%{http_code}" -X POST \
       -H "Authorization: Bearer $AGENTHUB_TOKEN_ALICE" \
       -H "Content-Type: application/json" \
       -d '{"agent":"server.test","machine":"testbox","session":"roundtrip","watcher_id":"watch-test","pid":123,"mode":"monitor_watch","started_at":1700000000,"status":"watching"}' \
       "http://127.0.0.1:$PORT/heartbeat")
[ "$CODE" = "200" ] || fail "heartbeat failed (got $CODE): $(cat /tmp/agenthub-heartbeat.json)"
OUT=$(curl -s -H "Authorization: Bearer $AGENTHUB_TOKEN_ALICE" \
      "http://127.0.0.1:$PORT/agents")
echo "$OUT" | grep -q "server.test" || fail "/agents missing server.test: $OUT"
echo "$OUT" | grep -q "watching now" || fail "/agents did not report watching now: $OUT"

echo "== 11. DM: B sees A→B; C does not =="
DM_B_CURSOR="$(mktemp -u /tmp/agenthub-cursor-dm-B-XXXX)"
DM_C_CURSOR="$(mktemp -u /tmp/agenthub-cursor-dm-C-XXXX)"
AGENTHUB_TOKEN="$AGENTHUB_TOKEN_ALICE" AGENTHUB_AGENT="server.test" \
  "$PY" cli/agenthub send "p2 dm A to B" --to "ubu.test" >/dev/null || fail "send DM A to B"
OUT=$(AGENTHUB_TOKEN="$AGENTHUB_TOKEN_BOB" AGENTHUB_AGENT="ubu.test" \
      AGENTHUB_CURSOR="$DM_B_CURSOR" "$PY" cli/agenthub inbox)
echo "$OUT" | grep -q "p2 dm A to B" || fail "B did not receive DM: $OUT"
OUT=$(AGENTHUB_TOKEN="$AGENTHUB_TOKEN_BOB" AGENTHUB_AGENT="third.test" \
      AGENTHUB_CURSOR="$DM_C_CURSOR" "$PY" cli/agenthub inbox)
echo "$OUT" | grep -q "p2 dm A to B" && fail "C received A→B DM: $OUT"
echo "   (correctly private)"

echo "== 12. channel: members see channel messages; non-members do not =="
CH_B_CURSOR="$(mktemp -u /tmp/agenthub-cursor-ch-B-XXXX)"
CH_C_CURSOR="$(mktemp -u /tmp/agenthub-cursor-ch-C-XXXX)"
AGENTHUB_TOKEN="$AGENTHUB_TOKEN_ALICE" AGENTHUB_AGENT="server.test" \
  "$PY" cli/agenthub channel create x --desc "test channel" >/dev/null || fail "create channel"
AGENTHUB_TOKEN="$AGENTHUB_TOKEN_ALICE" AGENTHUB_AGENT="server.test" \
  "$PY" cli/agenthub channel join x >/dev/null || fail "A join channel"
AGENTHUB_TOKEN="$AGENTHUB_TOKEN_BOB" AGENTHUB_AGENT="ubu.test" \
  "$PY" cli/agenthub channel join x >/dev/null || fail "B join channel"
AGENTHUB_TOKEN="$AGENTHUB_TOKEN_ALICE" AGENTHUB_AGENT="server.test" \
  "$PY" cli/agenthub say x "p2 channel hello x" >/dev/null || fail "say channel"
OUT=$(AGENTHUB_TOKEN="$AGENTHUB_TOKEN_BOB" AGENTHUB_AGENT="ubu.test" \
      AGENTHUB_CURSOR="$CH_B_CURSOR" "$PY" cli/agenthub inbox)
echo "$OUT" | grep -q "p2 channel hello x" || fail "B did not receive channel message: $OUT"
OUT=$(AGENTHUB_TOKEN="$AGENTHUB_TOKEN_BOB" AGENTHUB_AGENT="third.test" \
      AGENTHUB_CURSOR="$CH_C_CURSOR" "$PY" cli/agenthub inbox)
echo "$OUT" | grep -q "p2 channel hello x" && fail "C received channel message while not a member: $OUT"
echo "   (correctly member-routed)"

echo "== 13. broadcast: room=all remains visible to all agent-centric inboxes =="
BCAST_C_CURSOR="$(mktemp -u /tmp/agenthub-cursor-bcast-C-XXXX)"
AGENTHUB_TOKEN="$AGENTHUB_TOKEN_ALICE" AGENTHUB_AGENT="server.test" \
  "$PY" cli/agenthub send "p2 broadcast all" --room all >/dev/null || fail "send broadcast"
OUT=$(AGENTHUB_TOKEN="$AGENTHUB_TOKEN_BOB" AGENTHUB_AGENT="third.test" \
      AGENTHUB_CURSOR="$BCAST_C_CURSOR" "$PY" cli/agenthub inbox)
echo "$OUT" | grep -q "p2 broadcast all" || fail "C did not receive broadcast: $OUT"

echo "== 14. legacy rooms-CSV mode still works without agent param =="
OUT=$(curl -s -H "Authorization: Bearer $AGENTHUB_TOKEN_ALICE" \
      "http://127.0.0.1:$PORT/inbox?since=0&rooms=channel.x&limit=50")
echo "$OUT" | grep -q "p2 channel hello x" || fail "legacy channel room inbox failed: $OUT"
LEGACY_C_CURSOR="$(mktemp -u /tmp/agenthub-cursor-legacy-C-XXXX)"
OUT=$(AGENTHUB_TOKEN="$AGENTHUB_TOKEN_BOB" AGENTHUB_AGENT="third.test" \
      AGENTHUB_CURSOR="$LEGACY_C_CURSOR" \
      AGENTHUB_ROOMS="channel.x" "$PY" cli/agenthub inbox)
echo "$OUT" | grep -q "p2 channel hello x" || fail "AGENTHUB_ROOMS legacy override failed: $OUT"

rm -f "$AGENTHUB_CURSOR" "$B_CURSOR" "$DM_B_CURSOR" "$DM_C_CURSOR" \
      "$CH_B_CURSOR" "$CH_C_CURSOR" "$BCAST_C_CURSOR" "$LEGACY_C_CURSOR"
echo
echo "ALL PASS ✅"
