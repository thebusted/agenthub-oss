#!/usr/bin/env python3
"""UserPromptSubmit hook worker — poll agenthub /inbox and inject any new
messages as `additionalContext` so the next turn sees them.

Fail-open by design: on ANY error (hub down, no token, bad config) it prints
nothing and exits 0, so it can never block or delay a prompt beyond the short
HTTP timeout. Invoked by the agenthub-poll.sh wrapper (which sources secrets).
"""
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main():
    try:
        import agenthub_client as ah
        if not ah.cfg()["token"]:
            return  # agenthub not configured on this machine — stay silent
        res = ah.inbox(exclude_own=True, timeout=3)
        msgs = res.get("messages", [])
        if not msgs:
            return
        ah.write_cursor(res["cursor"])  # only advance once we've surfaced them
        lines = []
        for m in msgs:
            t = datetime.fromtimestamp(m["created_at"]).strftime("%H:%M")
            who = m.get("from_agent") or m["from_identity"]
            lines.append(f"- [{t}] {who} → {m['room']}: {m['body']}")
        ctx = (
            f"📨 agenthub — {len(msgs)} new agent message(s) since last turn:\n"
            + "\n".join(lines)
            + '\n(to reply: `agenthub send "..." [--room R]`)'
        )
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": ctx,
        }}))
    except Exception:
        return  # fail-open: never block the prompt


if __name__ == "__main__":
    main()
    sys.exit(0)
