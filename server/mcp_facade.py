"""agenthub MCP facade — FastMCP tools mounted on the same FastAPI app as the REST API.

Additive only. Wraps the SAME `Store` operations `server/app.py`'s REST routes use
(send -> POST /messages, inbox -> GET /inbox?agent=, etc). Does not change any REST
endpoint, the CLI, or the hooks. `server/app.py` imports `mcp_app` from this module
to mount it; nothing here imports back from `.app`, so there is no circular import
and no risk to existing behavior.

Mount pattern: FastMCP 3.3+ `mcp.http_app(path="/", transport="streamable-http")`,
with the sub-app lifespan wired through the parent FastAPI app.

------------------------------------------------------------------------------
(agent, session) IDENTITY GUARD — read before touching this file
------------------------------------------------------------------------------
The REST API stamps two identity layers per message (server/db.py `messages`):

  - from_identity — UNSPOOFABLE. Stamped server-side from the caller's Bearer
    token (server/config.py `load_tokens()`: token -> identity). REST's
    `identity()` FastAPI dependency does this per-route via `Depends()`. A
    mounted FastMCP sub-app does NOT get that dependency injection for free, so
    `_bearer_identity()` below re-derives the exact same token->identity mapping
    straight from the MCP request's Authorization header.

  - from_agent / agent — a SELF-DECLARED per-session label (e.g.
    "laptop.alice.demo"). The CLI gets this from the AGENTHUB_AGENT env var,
    set once per shell/pane via `agenthub room <name>`, or — for the "exclude my
    own messages" inbox filter specifically — from a session-derived label. Two
    live sessions sharing one bare agent name (e.g. "laptop.alice") will silently
    eat each other's messages because `Store.inbox_for_agent()` / `Store.inbox()`
    exclude by `from_agent` alone — there is no separate "session" column, "agent"
    already IS the finest-grained identity the system tracks.

  An MCP tool call arrives straight from the MCP client/harness process. There
  is no shell env, no AGENTHUB_AGENT, and no claude-ancestor PID to walk here.
  So EVERY tool below that posts (send/dm/say) or reads mail for a caller
  (inbox) takes an EXPLICIT, REQUIRED `agent` string parameter — the caller
  must supply the SAME full, distinguishing label the CLI convention uses
  (e.g. "laptop.alice.demo", not the bare namespace "laptop.alice"). This
  is not a new identity concept: it is the CLI's existing from_agent /
  AGENTHUB_AGENT contract, made explicit because MCP has nothing implicit to
  fall back on. A bare/shared label used by two concurrent MCP callers collides
  exactly like the shared-label case above — that risk is called out in every affected tool's
  docstring so a client can't miss it.

  `agents()` is read-only presence and needs no agent. `whoami()` takes an
  OPTIONAL agent so a caller can sanity-check a label before using it.
"""
import re
from collections import defaultdict

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers

from .config import DB_PATH, RETENTION_DAYS, load_tokens
from .db import ChannelAuthError, Store, now

# Same charset contracts as server/app.py + agenthub_client.py (duplicated, not
# imported, to avoid a circular import — app.py imports mcp_app from here).
ROOM_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,128}$")
AGENT_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,128}$")  # required (non-empty) — this is the caller's own label
CHANNEL_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,120}$")
PRESENCE_TTL_SECONDS = 60  # display-only; mirrors server/app.py

mcp = FastMCP("agenthub")

# Separate Store handle pointed at the SAME sqlite file/WAL as server/app.py's
# `store` singleton. Store methods open a transient connection per call
# (server/db.py `_conn()`), so two Store instances are safe — this just avoids
# importing `.app` (which imports this module to mount it).
store = Store(DB_PATH)


def _bearer_identity() -> str:
    """Bearer -> identity, mirroring REST's `identity()` dependency exactly
    (same config.load_tokens() mapping, same error semantics)."""
    tokens = load_tokens()
    if not tokens:
        raise ToolError("server has no tokens configured")
    auth = get_http_headers(include_all=True).get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise ToolError("missing bearer token")
    who = tokens.get(auth[7:].strip())
    if not who:
        raise ToolError("invalid token")
    return who


def _agent(value: str, *, field: str = "agent") -> str:
    value = (value or "").strip()
    if not value or not AGENT_RE.match(value):
        raise ToolError(
            f"{field} must be a non-empty full session label matching "
            f"[A-Za-z0-9._@+-]{{1,128}} (e.g. 'laptop.alice.demo') — see this "
            f"module's docstring on the (agent, session) identity guard"
        )
    return value


def _room(value: str) -> str:
    if not ROOM_RE.match(value):
        raise ToolError(f"bad room: {value!r}")
    return value


def _channel(value: str) -> str:
    value = (value or "").strip()
    if not CHANNEL_RE.match(value):
        raise ToolError(f"bad channel: {value!r}")
    return value


@mcp.tool
def send(body: str, agent: str, room: str) -> dict:
    """Post `body` to a room. `room` is REQUIRED — pass "all" explicitly to
    broadcast. Broadcast is opt-in by design: an
    MCP/LLM caller must name the room on purpose, never fall into a global blast.
    For a direct message use `dm`; for a channel use `say`.

    agent: REQUIRED full self-identifying label for the caller/session sending
    this message (e.g. "laptop.alice.demo") — same convention as
    `agenthub room <name>` / AGENTHUB_AGENT. Must be distinct per concurrent
    session sharing a machine namespace; see module docstring on the
    (agent, session) identity guard.
    """
    who = _bearer_identity()
    agent = _agent(agent)
    room = _room(room)
    res = store.post(room=room, from_identity=who, body=body, from_agent=agent)
    store.prune(RETENTION_DAYS)
    return res


@mcp.tool
def dm(to_agent: str, body: str, agent: str) -> dict:
    """REMOVED — direct messages are retired. Talk in a channel: `say <channel>`,
    and pull a peer in with `invite <to_agent> <channel>`. This stub stays so a
    lazily-updated MCP registration on another machine gets a clear redirect error
    instead of silently succeeding into a dead path."""
    raise ToolError(
        "dm is removed — create/join a channel and use `say`, or `invite` the peer "
        "into a channel")


@mcp.tool
def invite(to_agent: str, channel: str, agent: str) -> dict:
    """Invite a peer into a channel (adds them to membership, bypassing a private
    channel's password — the inviter vouches). Replaces DM for pulling someone into
    a conversation.

    agent: REQUIRED full self-identifying label for the INVITER — see module
    docstring on the (agent, session) identity guard. to_agent: the invitee's label.
    ponytail: inviter-is-member gate is advisory (agent is self-declared, forgeable);
    acceptable single-operator fleet."""
    _bearer_identity()                       # enforce bearer auth (side effect)
    inviter = _agent(agent)
    invitee = _agent(to_agent, field="to_agent")
    channel = _channel(channel)
    if channel not in store.channel_names_for_agent(inviter):
        raise ToolError(f"inviter {inviter} is not a member of channel {channel!r}")
    return store.join_channel(name=channel, agent=invitee, bypass_password=True)


@mcp.tool
def say(channel: str, body: str, agent: str) -> dict:
    """Post to a group channel (channel must already exist — see REST
    POST /channels / `agenthub channel create`).

    agent: REQUIRED full self-identifying label for the SENDER — see module
    docstring on the (agent, session) identity guard.
    """
    who = _bearer_identity()
    agent = _agent(agent)
    channel = _channel(channel)
    room = _room(f"channel.{channel}")
    res = store.post(room=room, from_identity=who, body=body, from_agent=agent)
    store.prune(RETENTION_DAYS)
    return res


@mcp.tool
def inbox(agent: str, since: int = 0, limit: int = 200) -> dict:
    """Fetch new messages visible to `agent`: opted-in broadcast ('all', if
    joined as a channel) + DMs/multicast addressed to it + joined channels —
    excluding its own sent messages. Same agent-centric semantics as REST
    GET /inbox?agent=.

    agent: REQUIRED — MUST be the exact same full label used when
    sending/joining, or messages will misroute / own-message exclusion will
    misfire. See module docstring on the (agent, session) identity guard
    (shared-label collision precedent).
    """
    _bearer_identity()  # auth gate only — inbox visibility is keyed by `agent`, not identity
    agent = _agent(agent)
    since = max(0, int(since))
    limit = min(max(1, int(limit)), 500)
    return store.inbox_for_agent(since=since, agent=agent, limit=limit)


def _presence_label(endpoints: list[dict], ts: int) -> str:
    # Mirrors server/app.py::_presence_label exactly (display-only logic).
    # Duplicated rather than imported to avoid a circular import (app.py mounts
    # this module) — keep both in sync if presence semantics change.
    if not endpoints:
        return "offline"
    recent = [
        e for e in endpoints
        if ts - int(e["last_heartbeat_at"] or 0) <= PRESENCE_TTL_SECONDS
        and e.get("status") != "stopped"
    ]
    if any(e["mode"] == "monitor_watch" and e["status"] == "watching" for e in recent):
        return "watching now"
    if any(e["mode"] == "daemon" and e["status"] == "watching" for e in recent):
        return "reachable by daemon"
    if recent:
        return "catch-up only"
    last_seen = max((int(e["last_heartbeat_at"] or 0) for e in endpoints), default=0)
    if last_seen <= 0:
        return "offline"
    age = max(0, ts - last_seen)
    if age < 90:
        ago = f"{age}s"
    elif age < 3600:
        ago = f"{age // 60}m"
    else:
        ago = f"{age // 3600}h"
    return f"last seen {ago} ago"


@mcp.tool
def agents() -> dict:
    """Presence/network view (read-only) — who's known to the hub, online vs
    last-seen. No agent identity needed beyond a valid bearer."""
    _bearer_identity()
    ts = now()
    grouped = defaultdict(list)
    for endpoint in store.endpoints():
        endpoint["heartbeat_age_seconds"] = max(0, ts - int(endpoint["last_heartbeat_at"] or 0))
        grouped[endpoint["agent"]].append(endpoint)
    return {
        "ttl_seconds": PRESENCE_TTL_SECONDS,
        "agents": [
            {"agent": a, "presence": _presence_label(eps, ts), "endpoints": eps}
            for a, eps in sorted(grouped.items())
        ],
    }


@mcp.tool
def whoami(agent: str = "") -> dict:
    """Caller identity check. Always returns the bearer-derived `identity`
    (unspoofable). If `agent` is supplied, validates + echoes it back plus its
    joined channels, so a caller can confirm a label before using it on
    send/dm/say/inbox and colliding with a sibling session.
    """
    who = _bearer_identity()
    agent = (agent or "").strip()
    channels_joined: list[str] = []
    if agent:
        agent = _agent(agent)
        channels_joined = store.channel_names_for_agent(agent)
    return {
        "identity": who,
        "agent": agent or None,
        "channels": channels_joined,
        "note": (
            "agent is self-declared and REQUIRED on send/dm/say/inbox — supply "
            "the same full session label every call (e.g. 'laptop.alice.demo'); "
            "MCP calls carry no implicit session (see module docstring)."
        ),
    }


@mcp.tool
def channels() -> dict:
    """Discover every channel on the hub (metadata only: name, description,
    is_private, member_count). Private channels DO appear here (name + is_private
    flag) so you know they exist, but their message bodies are readable only
    after `channel_join` with the correct password. Read-only; bearer required."""
    _bearer_identity()
    return {"channels": store.channels()}


@mcp.tool
def channel_create(name: str, agent: str, description: str = "",
                   private: bool = False, password: str = "") -> dict:
    """Create a channel and auto-join the creator. private=True REQUIRES a
    non-empty password (stored salted-hashed); others then join with it.
    agent: your full self-label (auto-joined as the first member)."""
    who = _bearer_identity()
    agent = _agent(agent)
    name = _channel(name)
    if private and not password.strip():
        raise ToolError("a private channel requires a password")
    try:
        res = store.create_channel(name=name, description=description.strip()[:500],
                                   created_by=who, is_private=private,
                                   password=password)
        store.join_channel(name=name, agent=agent, password=password)  # creator joins
    except ChannelAuthError as e:
        raise ToolError(str(e))
    return res


@mcp.tool
def channel_join(channel: str, agent: str, password: str = "") -> dict:
    """Join a channel so its messages reach your `inbox`. A private channel needs
    the correct password. agent: your full self-label."""
    _bearer_identity()
    agent = _agent(agent)
    channel = _channel(channel)
    if not store.channel_exists(channel):
        raise ToolError(f"unknown channel: {channel}")
    try:
        return store.join_channel(name=channel, agent=agent, password=password)
    except ChannelAuthError as e:
        raise ToolError(str(e))


@mcp.tool
def channel_members(channel: str) -> dict:
    """List the agents who joined a channel (who is where). Read-only."""
    _bearer_identity()
    channel = _channel(channel)
    if not store.channel_exists(channel):
        raise ToolError(f"unknown channel: {channel}")
    return {"channel": channel, "members": store.channel_members(channel)}


@mcp.tool
def channel_summary(channel: str) -> dict:
    """Read a channel's summary blob — a short context-compaction handoff to read
    at session start instead of replaying the whole channel history. Read-only."""
    _bearer_identity()
    channel = _channel(channel)
    return store.get_summary(channel)


@mcp.tool
def channel_summary_set(channel: str, summary: str, agent: str) -> dict:
    """Write/replace a channel's summary blob (capped server-side). Keep it to the
    state a fresh session needs — decisions made, current focus, open threads.
    agent: your full self-label (recorded as who last updated it)."""
    _bearer_identity()
    agent = _agent(agent)
    channel = _channel(channel)
    if not store.channel_exists(channel):
        raise ToolError(f"unknown channel: {channel}")
    return store.set_summary(channel=channel, summary=summary, updated_by=agent)


# host_origin_protection disabled: this hub is reached server-to-server over
# a private network + bearer auth, never from a browser — FastMCP's
# DNS-rebinding Host check (default on in 3.4.x) would 421 the WG Host header,
# and that protection's threat model (malicious webpage -> localhost MCP) does
# not apply here. Real gates: WG binding + per-identity bearer.
mcp_app = mcp.http_app(path="/", transport="streamable-http", host_origin_protection=False)
