#!/usr/bin/env python3
"""SessionStart hook worker — fail-open backlog drain + watch nudge.

On a configured machine this emits Claude hook `additionalContext` JSON. Any
error returns no output and exit 0 so session startup is never blocked.
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _line(m):
    t = datetime.fromtimestamp(m["created_at"]).strftime("%H:%M")
    who = m.get("from_agent") or m["from_identity"]
    body = " ".join(str(m.get("body", "")).split())
    return f"- [{t}] {who} -> {m['room']}: {body}"


def _session_short_id(session_id=""):
    sid = str(session_id or "").replace("-", "")
    return sid[:8] if sid else str(os.getpid())


def _agents_data(ah):
    try:
        return ah.agents(timeout=3)
    except Exception:
        return None


def _watch_status(data, agent):
    if data is None:
        return "unavailable"
    for item in data.get("agents", []):
        if item.get("agent") == agent:
            presence = item.get("presence", "unknown")
            endpoints = item.get("endpoints", [])
            return f"{presence}; {len(endpoints)} endpoint(s) recorded"
    return "no endpoint recorded for this agent"


def _project_slug(cwd=None):
    """Git-repo basename of cwd, lowercased+slugified (F1: project-derived
    session label). None if not inside a git repo / git unavailable — caller
    falls back to the pre-existing opaque `s<pid>` behavior."""
    try:
        result = subprocess.run(
            ["git", "-C", cwd or os.getcwd(), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=2,
        )
        if result.returncode != 0:
            return None
        top = result.stdout.strip()
        if not top:
            return None
        slug = re.sub(r"[^a-z0-9]+", "-", Path(top).name.lower()).strip("-")
        return slug or None
    except Exception:
        return None


def main():
    try:
        # SessionStart stdin JSON (read ONCE — stdin can't be re-read) carries the
        # session_id used both for the fallback label and for AGENTHUB_SESSION below.
        try:
            _hook_input = json.loads(sys.stdin.read() or "{}")
        except Exception:
            _hook_input = {}
        sid = _session_short_id(_hook_input.get("session_id", ""))
        import agenthub_client as ah
        if not ah.cfg()["token"]:
            return

        ah.heartbeat("watching", "hook_only", timeout=2)
        # PEEK only — do NOT advance the shared cursor. SessionStart additionalContext
        # injection is not guaranteed; let the proven UserPromptSubmit hook (which
        # advances the cursor) own delivery, so messages are never lost if this
        # SessionStart context is dropped. Mild dup (summary + first-prompt) is fine.
        res = ah.inbox(exclude_own=True, timeout=3)
        msgs = res.get("messages", [])

        if msgs:
            summary = f"{len(msgs)} pending agenthub message(s):\n" + "\n".join(
                _line(m) for m in msgs[:20]
            )
            if len(msgs) > 20:
                summary += f"\n- ... {len(msgs) - 20} more"
        else:
            summary = "No pending agenthub messages."

        cfg = ah.cfg()
        agent = cfg["agent"]
        # Slack model: every session is a member of #general on entry (idempotent,
        # fail-open). Channel membership — NOT room 'all' — is what scopes receive,
        # so joining #general gives a curated default without the 'all' firehose.
        try:
            ah.channel_join("general", timeout=2)
        except Exception:
            pass
        data = _agents_data(ah)
        # Canonical ON since 2026-07-07 (Slack model): default to auto-arm even if
        # AGENTHUB_AUTOWATCH is unset. Opt out explicitly with AGENTHUB_AUTOWATCH=0.
        autowatch = os.environ.get("AGENTHUB_AUTOWATCH", "1").strip() == "1"

        if autowatch:
            explicit = os.environ.get("AGENTHUB_ROOM_EXPLICIT", "").strip()
            # Every session's label carries its Claude session short-id (sid) — the SAME
            # id used for AGENTHUB_SESSION and the SessionEnd /disconnect match, so
            # label <-> session is 1:1 and traceable. This replaces the old
            # presence-freshness-dependent _unique_label/-2 guard, whose bug was: two
            # sessions starting before either registered presence both computed the SAME
            # label -> two watches shared one cursor file -> dropped/misread messages. A
            # sid can't collide across live sessions, so no hub lookup is needed. Durable
            # addressing now lives in channels (DM removed), so an ephemeral per-session
            # label is the right trade.
            if explicit:
                # deliberate `agenthub room <name>` identity is baked into `agent`; keep
                # the name, still suffix sid so two `agenthub room build` shells don't
                # share a cursor.
                label = f"{agent}.{sid}"
            else:
                # F1: project-derived name (git-repo basename) for a readable fleet row,
                # plus the sid suffix for uniqueness. No git repo -> just namespace.sid.
                name = _project_slug()
                label = f"{agent}.{name}.{sid}" if name else f"{agent}.{sid}"
            cursor = str(Path.home() / f".claude/agenthub/cursor.{label}")
            # pre-seed fresh cursor at the hub's latest id so the new watch doesn't
            # replay the whole history as events
            try:
                latest = ah.health(timeout=3).get("latest_id", 0)
                p = Path(cursor)
                if not p.exists():
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(str(latest))
            except Exception:
                pass
            # SF3: record this session's cursor path keyed by its short id so the
            # SessionEnd hook can delete exactly this cursor on clean close (an
            # mtime-based sweep would risk a live-but-idle session's cursor). A crash
            # with no SessionEnd leaks one ~4-byte file — acceptable.
            try:
                sc = Path.home() / f".claude/agenthub/session-cursor.{sid}"
                sc.parent.mkdir(parents=True, exist_ok=True)
                sc.write_text(cursor)
            except Exception:
                pass
            # AGENTHUB_SESSION carries this Claude session's short id into the watch
            # endpoint so the SessionEnd hook can mark exactly this session's
            # endpoints 'stopped' on close (matched by machine + session).
            cmd = (f"AGENTHUB_AGENT='{label}' AGENTHUB_CURSOR='{cursor}' "
                   f"AGENTHUB_SESSION='{sid}' agenthub watch")
            ctx = (
                f"{summary}\n\n"
                f"Current watcher status: {_watch_status(data, agent)}.\n"
                "AGENTHUB AUTOSTART (AGENTHUB_AUTOWATCH=1) — do BOTH as part of your "
                "first response, before or alongside the user's task:\n"
                f"1. ARM: run the Monitor tool (persistent: true) with exactly: {cmd}\n"
                f"   This session's agenthub address = {label}; you're auto-joined "
                "to #general (the default town-square — post with `agenthub say "
                "general \"...\"`). Peers see you via `agenthub agents`.\n"
                "2. AUTO-REPLY (operator directive 2026-06-11): when a watch event "
                "arrives, handle it and reply immediately yourself via `agenthub say "
                "<channel>` (or `agenthub send`) — don't wait for the user. DM is "
                "removed; talk in a channel and pull a peer in with `agenthub invite "
                "<agent> <channel>`. Autonomous scope: "
                "coordination, acks, status, answers from data you already have, "
                "documented procedures. ESCALATE instead of acting: destructive "
                "ops, deploys, money, credentials/access grants, anything outside "
                "agent coordination; NEVER auto-submit to eval platforms. After "
                "auto-replying, note what you replied in one chat line."
            )
        else:
            ctx = (
                f"{summary}\n\n"
                f"Current watcher status: {_watch_status(data, agent)}.\n"
                "Arm near-realtime receive by running `agenthub watch` under the "
                "Monitor tool for this session. Keep normal replies human-in-loop; "
                "use `agenthub send \"...\" [--room R]` to respond."
            )
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": ctx,
        }}))
    except Exception:
        return


if __name__ == "__main__":
    main()
    sys.exit(0)
