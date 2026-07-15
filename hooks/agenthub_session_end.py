#!/usr/bin/env python3
"""SessionEnd hook worker — mark this session's agenthub endpoints 'stopped' so
the fleet drops it at once instead of waiting for the stale-prune. Fail-open: any
error returns no output and exit 0 so session teardown is never blocked.

Matched by (machine, session): the SessionStart hook injected this session's
short id into the watch endpoint via AGENTHUB_SESSION, and we recompute the same
short id here from the SessionEnd stdin session_id.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main():
    try:
        try:
            data = json.loads(sys.stdin.read() or "{}")
        except Exception:
            data = {}
        sid = str(data.get("session_id", "")).replace("-", "")[:8]
        if not sid:
            return
        # SF3: delete exactly this session's cursor + its sidecar so they don't
        # accumulate. Own try so a failure never blocks the disconnect below.
        try:
            sc = Path.home() / f".claude/agenthub/session-cursor.{sid}"
            if sc.exists():
                cursor_path = sc.read_text().strip()
                if cursor_path:
                    Path(cursor_path).unlink(missing_ok=True)
                sc.unlink(missing_ok=True)
        except Exception:
            pass
        os.environ["AGENTHUB_SESSION"] = sid  # so cfg() keys disconnect to this session
        import agenthub_client as ah
        if not ah.cfg()["token"]:
            return
        ah.disconnect(timeout=3)
    except Exception:
        return


if __name__ == "__main__":
    main()
    sys.exit(0)
