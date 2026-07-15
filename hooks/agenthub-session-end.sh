#!/usr/bin/env bash
# agenthub SessionEnd hook — sources ~/.claude/.secrets then marks this session's
# endpoints 'stopped' so the fleet drops it immediately (instead of the stale-prune
# waiting ENDPOINT_STALE_SECONDS). Fail-open: any error → exit 0, no output.
#
# Register in ~/.claude/settings.json:
#   "hooks": { "SessionEnd": [ { "hooks": [
#     { "type": "command", "command": "/path/to/agenthub/hooks/agenthub-session-end.sh" }
#   ] } ] }
set -uo pipefail
if [ -r "$HOME/.claude/.secrets" ]; then
  set -a; . "$HOME/.claude/.secrets" 2>/dev/null; set +a
fi
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
python3 "$DIR/agenthub_session_end.py" 2>/dev/null || true
exit 0
