"""agenthub client core — shared by the CLI and the UserPromptSubmit hook.

Send a message to a room; poll an inbox since a cursor. The cursor is stored
locally per agent so the hook only ever injects messages it hasn't seen.
Config via env (see README): AGENTHUB_URL, AGENTHUB_TOKEN, AGENTHUB_AGENT.
"""
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HOME = Path.home()
ROOM_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,128}$")
AGENT_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,128}$")
CHANNEL_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,120}$")


class AgentHubError(Exception):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def cfg():
    agent = os.environ.get("AGENTHUB_AGENT", "").strip() or socket.gethostname()
    rooms_raw = os.environ.get("AGENTHUB_ROOMS", "").strip()
    rooms = rooms_raw or "all"
    machine = os.environ.get("AGENTHUB_MACHINE", "").strip() or socket.gethostname()
    session = (
        os.environ.get("AGENTHUB_SESSION", "").strip()
        or os.environ.get("CLAUDE_SESSION_ID", "").strip()
    )
    return {
        "url": os.environ.get("AGENTHUB_URL", "http://localhost:8771").rstrip("/"),
        "token": os.environ.get("AGENTHUB_TOKEN", ""),
        "agent": agent,
        "machine": machine,
        "session": session,
        "rooms": [r.strip() for r in rooms.split(",") if r.strip()],
        "rooms_explicit": bool(rooms_raw),
        "cursor_file": os.environ.get(
            "AGENTHUB_CURSOR", str(HOME / ".claude/agenthub/cursor")),
        "watch_health_file": os.environ.get(
            "AGENTHUB_WATCH_HEALTH", str(HOME / ".claude/agenthub/watch.health")),
    }


def _http(method, path, body=None, timeout=20, require_token=True):
    c = cfg()
    if require_token and not c["token"]:
        raise AgentHubError("AGENTHUB_TOKEN not set")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(c["url"] + path, data=data, method=method)
    if c["token"]:
        req.add_header("Authorization", f"Bearer {c['token']}")
    # Cloudflare WAF blocks the default Python-urllib UA with error 1010.
    req.add_header("User-Agent", "agenthub-client/0.1")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            try:
                return json.loads(raw)
            except ValueError as e:
                raise AgentHubError(f"bad JSON from {path}: {e}") from e
    except urllib.error.HTTPError as e:
        raise AgentHubError(
            f"HTTP {e.code} {path}: {e.read().decode(errors='replace')}",
            code=e.code,
        )
    except urllib.error.URLError as e:
        raise AgentHubError(f"cannot reach {c['url']}: {e.reason}")


# ---- cursor -----------------------------------------------------------------

def read_cursor(path: str | None = None) -> int:
    p = Path(path or cfg()["cursor_file"])
    try:
        return int(p.read_text().strip() or "0")
    except (FileNotFoundError, ValueError):
        return 0


def write_cursor(value: int, path: str | None = None):
    p = Path(path or cfg()["cursor_file"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(int(value)))


def write_watch_health(status: str, detail: str = "", path: str | None = None):
    p = Path(path or cfg()["watch_health_file"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "ts": int(time.time()),
        "status": status,
        "detail": detail[:300],
    }, sort_keys=True))


# ---- operations -------------------------------------------------------------

def send(body: str, room: str = "", to_agent: str | None = None) -> dict:
    # Phase 2: NO implicit broadcast. Must address: to_agent (1-n) or an explicit room.
    if to_agent:
        # to_agent may be ONE peer (DM, 1-1) or a comma list (addressed multicast, 1-n).
        parts = [p.strip() for p in to_agent.split(",") if p.strip()]
        for p in parts:
            if not AGENT_RE.match(p):
                raise AgentHubError(f"bad agent: {p!r}")
        to_agent = ",".join(parts)
    if not to_agent and not room:
        raise AgentHubError(
            "no recipient: use to_agent for 1-n, or room (broadcast is opt-in via --room all)")
    if room and not ROOM_RE.match(room):
        raise AgentHubError(f"bad room: {room!r}")
    payload = {"body": body, "from_agent": cfg()["agent"]}
    if room:
        payload["room"] = room
    if to_agent:
        payload["to_agent"] = to_agent
    return _http("POST", "/messages", payload)


# NOTE: the public `dm()` verb was removed (DM retired). `send(to_agent=...)` stays as
# the addressed transport that `delegate` uses internally; talk to people via channels
# (`say`) + `invite`.


def _channel_room(name: str) -> str:
    if not CHANNEL_RE.match(name):
        raise AgentHubError(f"bad channel: {name!r}")
    room = f"channel.{name}"
    if not ROOM_RE.match(room):
        raise AgentHubError(f"bad channel room: {room!r}")
    return room


def say(channel: str, body: str) -> dict:
    return send(body, room=_channel_room(channel))


def channel_create(name: str, description: str = "", private: bool = False,
                   password: str = "", timeout=20) -> dict:
    if not CHANNEL_RE.match(name):
        raise AgentHubError(f"bad channel: {name!r}")
    return _http("POST", "/channels",
                 {"name": name, "description": description or "",
                  "is_private": bool(private), "password": password or ""},
                 timeout=timeout)


def channel_join(name: str, agent: str | None = None, password: str = "",
                timeout=20) -> dict:
    if not CHANNEL_RE.match(name):
        raise AgentHubError(f"bad channel: {name!r}")
    agent = agent or cfg()["agent"]
    path_name = urllib.parse.quote(name, safe="")
    return _http("POST", f"/channels/{path_name}/join",
                 {"agent": agent, "password": password or ""}, timeout=timeout)


def channel_leave(name: str, agent: str | None = None) -> dict:
    if not CHANNEL_RE.match(name):
        raise AgentHubError(f"bad channel: {name!r}")
    agent = agent or cfg()["agent"]
    path_name = urllib.parse.quote(name, safe="")
    return _http("POST", f"/channels/{path_name}/leave", {"agent": agent})


def invite(agent: str, channel: str, from_agent: str | None = None, timeout=20) -> dict:
    """Invite a peer into a channel (adds them to membership, bypassing a private
    channel's password). Replaces DM for pulling someone into a conversation."""
    if not CHANNEL_RE.match(channel):
        raise AgentHubError(f"bad channel: {channel!r}")
    if not AGENT_RE.match(agent):
        raise AgentHubError(f"bad agent: {agent!r}")
    from_agent = from_agent or cfg()["agent"]
    path_name = urllib.parse.quote(channel, safe="")
    return _http("POST", f"/channels/{path_name}/invite",
                 {"agent": agent, "from_agent": from_agent}, timeout=timeout)


def channels(timeout=20) -> list[dict]:
    return _http("GET", "/channels", timeout=timeout)["channels"]


def channel_members(name: str, timeout=20) -> list[dict]:
    if not CHANNEL_RE.match(name):
        raise AgentHubError(f"bad channel: {name!r}")
    path_name = urllib.parse.quote(name, safe="")
    return _http("GET", f"/channels/{path_name}/members", timeout=timeout)["members"]


def channel_summary(name: str, timeout=20) -> dict:
    """Read a channel's summary blob (context-compaction handoff)."""
    if not CHANNEL_RE.match(name):
        raise AgentHubError(f"bad channel: {name!r}")
    path_name = urllib.parse.quote(name, safe="")
    return _http("GET", f"/channels/{path_name}/summary", timeout=timeout)


def set_channel_summary(name: str, summary: str, timeout=20) -> dict:
    """Write/replace a channel's summary blob (capped server-side)."""
    if not CHANNEL_RE.match(name):
        raise AgentHubError(f"bad channel: {name!r}")
    path_name = urllib.parse.quote(name, safe="")
    return _http("POST", f"/channels/{path_name}/summary",
                 {"summary": summary, "agent": cfg()["agent"]}, timeout=timeout)


def joined_channels(agent: str | None = None, timeout=5) -> list[str]:
    agent = agent or cfg()["agent"]
    joined = []
    for channel in channels(timeout=timeout):
        name = channel.get("name", "")
        if not name:
            continue
        try:
            members = channel_members(name, timeout=timeout)
        except AgentHubError:
            continue
        if any(m.get("agent") == agent for m in members):
            joined.append(name)
    return joined


def inbox(since: int | None = None, rooms=None, exclude_own=True,
          limit=200, timeout=20, watcher_id: str = "", mode: str = "") -> dict:
    c = cfg()
    if since is None:
        since = read_cursor()
    rooms_provided = rooms is not None
    rooms = rooms or c["rooms"]
    # agent-centric is the DEFAULT (broadcast 'all' + DMs + joined channels). Use legacy
    # rooms-CSV ONLY when the caller passes rooms= (CLI --rooms), wants own messages, OR
    # AGENTHUB_ROOMS names SPECIFIC non-broadcast rooms. AGENTHUB_ROOMS="all" must NOT
    # force legacy — that silently dropped every DM/channel message (TC1 2026-06-07).
    env_specific = c["rooms_explicit"] and rooms != ["all"]
    legacy_rooms = rooms_provided or env_specific or (not exclude_own)
    params = {
        "since": since,
        "limit": limit,
    }
    if legacy_rooms:
        params.update({
            "rooms": ",".join(rooms),
            "exclude_agent": c["agent"] if exclude_own else "",
        })
    else:
        params["agent"] = c["agent"]
    if watcher_id and not legacy_rooms:
        params.update({
            "agent": c["agent"],
            "machine": c["machine"],
            "session": c["session"],
            "watcher_id": watcher_id,
        })
    if mode:
        params["mode"] = mode
    qs = urllib.parse.urlencode(params)
    return _http("GET", f"/inbox?{qs}", timeout=timeout)


def history(room="all", limit=50) -> list:
    qs = urllib.parse.urlencode({"room": room, "limit": limit})
    return _http("GET", f"/messages?{qs}")["messages"]


def health(timeout=5) -> dict:
    return _http("GET", "/health", timeout=timeout, require_token=False)


def agents(timeout=5) -> dict:
    return _http("GET", "/agents", timeout=timeout)


def heartbeat(status: str, mode: str, watcher_id: str | None = None,
              started_at: int | None = None, timeout=5) -> dict | None:
    """Best-effort endpoint heartbeat. Returns None on any failure."""
    c = cfg()
    try:
        return _http("POST", "/heartbeat", {
            "agent": c["agent"],
            "machine": c["machine"],
            "session": c["session"],
            "watcher_id": watcher_id,
            "pid": os.getpid(),
            "mode": mode,
            "started_at": int(started_at or time.time()),
            "status": status,
        }, timeout=timeout)
    except Exception:
        return None


def disconnect(timeout=5) -> dict | None:
    """Mark this session's endpoints 'stopped' (SessionEnd hook). Best-effort;
    keyed by (machine, session) because the hook runs in a different process
    than the watcher and can't reconstruct the pid-based watcher_id."""
    c = cfg()
    if not c["session"]:
        return None
    try:
        return _http("POST", "/disconnect",
                     {"machine": c["machine"], "session": c["session"]}, timeout=timeout)
    except Exception:
        return None
