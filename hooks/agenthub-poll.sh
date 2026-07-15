#!/usr/bin/env bash
# agenthub UserPromptSubmit hook — sources ~/.claude/.secrets (for AGENTHUB_TOKEN
# + AGENTHUB_URL) then runs the poller. Fail-open: any error → exit 0, no output.
#
# Register in ~/.claude/settings.json:
#   "hooks": { "UserPromptSubmit": [ { "hooks": [
#     { "type": "command", "command": "/path/to/agenthub/hooks/agenthub-poll.sh" }
#   ] } ] }
set -uo pipefail
if [ -r "$HOME/.claude/.secrets" ]; then
  set -a; . "$HOME/.claude/.secrets" 2>/dev/null; set +a
fi
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
python3 "$DIR/agenthub_poll.py" 2>/dev/null || true
exit 0
