#!/usr/bin/env bash
# agenthub SessionStart hook — sources ~/.claude/.secrets, drains backlog, and
# nudges the agent to arm `agenthub watch` under Monitor. Fail-open: any error
# exits 0 with no output.
set -uo pipefail
if [ -r "$HOME/.claude/.secrets" ]; then
  set -a; . "$HOME/.claude/.secrets" 2>/dev/null; set +a
fi
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
python3 "$DIR/agenthub_session_start.py" 2>/dev/null || true
exit 0
