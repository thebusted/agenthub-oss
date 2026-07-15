"""agenthub REST API — cross-machine agent-to-agent message hub.

Bearer auth → server-attributed sender identity. Plaintext append-log + cursor
inbox. The receiving agent polls /inbox (via a UserPromptSubmit hook or an
`agenthub watch` loop under the harness Monitor tool).
Run: uvicorn server.app:app --host 0.0.0.0 --port 8771
"""
import re
import secrets
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, field_validator, model_validator

from .config import (DB_PATH, MAX_AGENT_HOPS, RETENTION_DAYS, UI_IDENTITY,
                     load_tokens, load_ui_creds)
from .db import ChannelAuthError, Store, now
from .mcp_facade import mcp_app


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with mcp_app.lifespan(app):
        yield


app = FastAPI(title="agenthub", version="0.1.0", lifespan=lifespan)
store = Store(DB_PATH)


@app.exception_handler(ChannelAuthError)
async def _channel_auth_handler(request, exc: ChannelAuthError):
    return JSONResponse(status_code=403, content={"detail": str(exc)})

ROOM_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,128}$")
AGENT_RE = re.compile(r"^[A-Za-z0-9._@+-]{0,128}$")
CHANNEL_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,120}$")
ENDPOINT_RE = re.compile(r"^[A-Za-z0-9._@+:-]{0,128}$")
MAX_BODY = 16000
PRESENCE_TTL_SECONDS = 60

# ---- agent-to-agent loop guard ----------------------------------------------
# Per-room count of consecutive agent messages with no human (dashboard) message.
# A human message resets the room to 0; an agent message increments it and is
# rejected once it would exceed MAX_AGENT_HOPS. Off when MAX_AGENT_HOPS == 0.
# ponytail: in-memory module state — resets on server restart, which is fine for
# a runaway guard (a restart is a fresh start anyway).
_hop_counts: dict[str, int] = {}


def _loop_guard_check(room: str) -> None:
    """Raise 429 if this room has hit its consecutive-agent-message ceiling.
    Call for agent (bearer) messages only; a human dashboard message calls
    `_loop_guard_reset` instead."""
    if MAX_AGENT_HOPS <= 0:
        return
    n = _hop_counts.get(room, 0) + 1
    _hop_counts[room] = n
    if n > MAX_AGENT_HOPS:
        raise HTTPException(
            429,
            f"agent-to-agent loop guard tripped for room {room!r} "
            f"({MAX_AGENT_HOPS} consecutive agent messages with no human). "
            f"A human/dashboard message to this room resets it.",
        )


def _loop_guard_reset(room: str) -> None:
    _hop_counts[room] = 0


def identity(authorization: str = Header(default="")) -> str:
    tokens = load_tokens()
    if not tokens:
        raise HTTPException(503, "server has no tokens configured")
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    who = tokens.get(authorization[7:].strip())
    if not who:
        raise HTTPException(401, "invalid token")
    return who


# Dashboard UI auth — separate from the bearer identity used by agents/CLI/hook.
# The browser authenticates with HTTP Basic; agents keep using Bearer tokens.
STATIC_DIR = Path(__file__).parent / "static"
_basic = HTTPBasic(auto_error=True)


def basic_auth(credentials: HTTPBasicCredentials = Depends(_basic)) -> str:
    creds = load_ui_creds()
    if not creds:
        raise HTTPException(503, "dashboard UI is not configured")
    user_ok = secrets.compare_digest(credentials.username.encode(), creds[0].encode())
    pass_ok = secrets.compare_digest(credentials.password.encode(), creds[1].encode())
    if not (user_ok and pass_ok):
        raise HTTPException(
            401, "invalid credentials", headers={"WWW-Authenticate": "Basic"}
        )
    return credentials.username


class PostBody(BaseModel):
    room: str = "all"
    body: str
    from_agent: str = ""
    to_agent: str = ""

    @field_validator("room")
    @classmethod
    def _room_ok(cls, v):
        if not ROOM_RE.match(v):
            raise ValueError("room must match [A-Za-z0-9._@+-]{1,128}")
        return v

    @field_validator("from_agent")
    @classmethod
    def _agent_ok(cls, v):
        if not AGENT_RE.match(v):
            raise ValueError("from_agent must match [A-Za-z0-9._@+-]{0,128}")
        return v

    @field_validator("to_agent")
    @classmethod
    def _to_agent_ok(cls, v):
        # one peer (DM) OR a comma list (addressed multicast, 1-n). Validate each part.
        v = (v or "").strip()
        if not v:
            return ""
        parts = [p.strip() for p in v.split(",") if p.strip()]
        for p in parts:
            if not AGENT_RE.match(p):
                raise ValueError("each to_agent must match [A-Za-z0-9._@+-]{0,128}")
        return ",".join(parts)

    @field_validator("body")
    @classmethod
    def _body_ok(cls, v):
        v = (v or "").strip()
        if not v:
            raise ValueError("body is empty")
        if len(v) > MAX_BODY:
            raise ValueError(f"body too long (> {MAX_BODY} chars)")
        return v


class ChannelBody(BaseModel):
    name: str
    description: str = ""
    is_private: bool = False
    password: str = ""

    @field_validator("name")
    @classmethod
    def _name_ok(cls, v):
        v = (v or "").strip()
        if not CHANNEL_RE.match(v):
            raise ValueError("channel name must match [A-Za-z0-9._@+-]{1,120}")
        return v

    @field_validator("description")
    @classmethod
    def _description_ok(cls, v):
        return (v or "").strip()[:500]

    @model_validator(mode="after")
    def _private_needs_password(self):
        if self.is_private and not self.password.strip():
            raise ValueError("a private channel requires a password")
        return self


class ChannelMemberBody(BaseModel):
    agent: str
    password: str = ""

    @field_validator("agent")
    @classmethod
    def _agent_required_ok(cls, v):
        v = (v or "").strip()
        if not v or not AGENT_RE.match(v):
            raise ValueError("agent must match [A-Za-z0-9._@+-]{1,128}")
        return v


class ChannelInviteBody(BaseModel):
    agent: str        # invitee — added to the channel, password bypassed
    from_agent: str   # inviter — self-declared (forgeable); advisory member-gate only

    @field_validator("agent", "from_agent")
    @classmethod
    def _agent_required_ok(cls, v):
        v = (v or "").strip()
        if not v or not AGENT_RE.match(v):
            raise ValueError("agent must match [A-Za-z0-9._@+-]{1,128}")
        return v


class SummaryBody(BaseModel):
    summary: str
    agent: str = ""

    @field_validator("agent")
    @classmethod
    def _agent_ok(cls, v):
        v = (v or "").strip()
        if v and not AGENT_RE.match(v):
            raise ValueError("agent must match [A-Za-z0-9._@+-]{0,128}")
        return v


class HeartbeatBody(BaseModel):
    agent: str
    machine: str = ""
    session: str = ""
    watcher_id: str | None = None
    pid: int = 0
    mode: Literal["monitor_watch", "daemon", "cron", "hook_only"] = "monitor_watch"
    started_at: int = 0
    status: Literal["watching", "degraded", "auth_failed", "stopped"] = "watching"

    @field_validator("agent")
    @classmethod
    def _agent_required_ok(cls, v):
        v = (v or "").strip()
        if not v or not AGENT_RE.match(v):
            raise ValueError("agent must match [A-Za-z0-9._@+-]{1,128}")
        return v

    @field_validator("machine", "session")
    @classmethod
    def _endpoint_label_ok(cls, v):
        v = (v or "").strip()
        if not ENDPOINT_RE.match(v):
            raise ValueError("endpoint labels must match [A-Za-z0-9._@+:-]{0,128}")
        return v

    @field_validator("watcher_id")
    @classmethod
    def _watcher_ok(cls, v):
        v = (v or "").strip()
        if not v:
            return None
        if not ENDPOINT_RE.match(v):
            raise ValueError("watcher_id must match [A-Za-z0-9._@+:-]{1,128}")
        return v


class DisconnectBody(BaseModel):
    machine: str = ""
    session: str

    @field_validator("machine", "session")
    @classmethod
    def _endpoint_label_ok(cls, v):
        v = (v or "").strip()
        if not ENDPOINT_RE.match(v):
            raise ValueError("endpoint labels must match [A-Za-z0-9._@+:-]{0,128}")
        return v


@app.get("/health")
def health():
    return {"status": "ok", "count": store.count(), "latest_id": store.latest_message_id()}


def _resolve_routing(from_agent: str, to_agent: str, room: str) -> tuple[str, str]:
    """Derive (room, to_agent) for an addressed message. 1 recipient -> canonical
    dm.x--y room; 2+ -> 'multi' (delivery is by to_agent membership)."""
    if to_agent:
        if not from_agent:
            raise HTTPException(422, "from_agent is required for an addressed message")
        recipients = sorted(t for t in to_agent.split(",") if t)
        if len(recipients) == 1:
            x, y = sorted([from_agent, recipients[0]])
            room = f"dm.{x}--{y}"          # 1-1 DM keeps its canonical pair room
        else:
            room = "multi"                 # 1-n: delivery is by to_agent membership
        if not ROOM_RE.match(room):
            raise HTTPException(422, f"bad derived room: {room!r}")
        to_agent = ",".join(recipients)
    return room, to_agent


@app.post("/messages")
def post_message(body: PostBody, who: str = Depends(identity)):
    room, to_agent = _resolve_routing(body.from_agent, body.to_agent, body.room)
    _loop_guard_check(room)  # bearer/agent message — counts toward the hop ceiling
    res = store.post(room=room, from_identity=who, body=body.body,
                     from_agent=body.from_agent, to_agent=to_agent)
    store.prune(RETENTION_DAYS)  # lazy retention
    return res


@app.get("/inbox")
def inbox(since: int = Query(default=0, ge=0),
          rooms: str = Query(default="all"),
          limit: int = Query(default=200, le=500),
          exclude_agent: str = Query(default=""),
          agent: str | None = Query(default=None),
          machine: str = Query(default=""),
          session: str = Query(default=""),
          watcher_id: str = Query(default=""),
          who: str = Depends(identity)):
    if agent is not None:
        agent = agent.strip()
        if not agent or not AGENT_RE.match(agent):
            raise HTTPException(422, f"bad agent: {agent!r}")
        res = store.inbox_for_agent(since=since, agent=agent, limit=limit)
        if watcher_id:
            try:
                store.touch_poll_success(identity=who, agent=agent, machine=machine,
                                         session=session, watcher_id=watcher_id)
            except Exception:
                pass
        return res

    room_list = [r.strip() for r in rooms.split(",") if r.strip()]
    for r in room_list:
        if not ROOM_RE.match(r):
            raise HTTPException(422, f"bad room: {r!r}")
    res = store.inbox(since=since, rooms=room_list, limit=limit,
                      exclude_agent=exclude_agent)
    if watcher_id:
        try:
            store.touch_poll_success(identity=who, agent=agent, machine=machine,
                                     session=session, watcher_id=watcher_id)
        except Exception:
            pass  # presence touch is best-effort; never break message delivery
    return res


def _channel_name_ok(name: str) -> str:
    name = (name or "").strip()
    if not CHANNEL_RE.match(name):
        raise HTTPException(422, f"bad channel: {name!r}")
    room = f"channel.{name}"
    if not ROOM_RE.match(room):
        raise HTTPException(422, f"bad channel room: {room!r}")
    return name


@app.post("/channels")
def create_channel(body: ChannelBody, who: str = Depends(identity)):
    name = _channel_name_ok(body.name)
    return store.create_channel(name=name, description=body.description,
                                created_by=who, is_private=body.is_private,
                                password=body.password)


@app.post("/channels/{name}/join")
def join_channel(name: str, body: ChannelMemberBody, who: str = Depends(identity)):
    name = _channel_name_ok(name)
    if not store.channel_exists(name):
        raise HTTPException(404, f"unknown channel: {name}")
    return store.join_channel(name=name, agent=body.agent, password=body.password)


@app.post("/channels/{name}/leave")
def leave_channel(name: str, body: ChannelMemberBody, who: str = Depends(identity)):
    name = _channel_name_ok(name)
    store.leave_channel(name=name, agent=body.agent)
    return {"status": "ok", "channel": name, "agent": body.agent}


@app.post("/channels/{name}/invite")
def invite_to_channel(name: str, body: ChannelInviteBody, who: str = Depends(identity)):
    """Invite a peer into a channel — replaces DM as the way to pull someone into a
    conversation. Adds the invitee to membership, bypassing a private channel's
    password (the inviter vouches). ponytail: the inviter-is-member gate is advisory —
    from_agent is self-declared and the bearer identity is machine-level, so it's
    forgeable by design; acceptable in a single-operator fleet where every token
    belongs to the same operator. It's hygiene, not a security boundary."""
    name = _channel_name_ok(name)
    if not store.channel_exists(name):
        raise HTTPException(404, f"unknown channel: {name}")
    if name not in store.channel_names_for_agent(body.from_agent):
        raise HTTPException(403, "inviter is not a member of this channel")
    return store.join_channel(name=name, agent=body.agent, bypass_password=True)


@app.get("/channels")
def channels(who: str = Depends(identity)):
    return {"channels": store.channels()}


@app.get("/channels/{name}/members")
def channel_members(name: str, who: str = Depends(identity)):
    name = _channel_name_ok(name)
    return {"channel": name, "members": store.channel_members(name)}


@app.get("/channels/{name}/summary")
def get_summary(name: str, who: str = Depends(identity)):
    """Read a channel's summary blob — a context-compaction handoff agents read at
    session start instead of replaying full scrollback."""
    name = _channel_name_ok(name)
    return store.get_summary(name)


@app.post("/channels/{name}/summary")
def set_summary(name: str, body: SummaryBody, who: str = Depends(identity)):
    """Write a channel's summary blob (capped server-side). Any member can update it."""
    name = _channel_name_ok(name)
    if not store.channel_exists(name):
        raise HTTPException(404, f"unknown channel: {name}")
    return store.set_summary(channel=name, summary=body.summary, updated_by=body.agent or who)


@app.get("/messages")
def history(room: str = Query(default="all"), limit: int = Query(default=50, le=200),
            agent: str = Query(default=""), who: str = Depends(identity)):
    if not ROOM_RE.match(room):
        raise HTTPException(422, f"bad room: {room!r}")
    # private channel: history is readable only by a member (join with the password)
    if room.startswith("channel."):
        cname = room[len("channel."):]
        meta = store.channel_meta(cname)
        if meta and meta["is_private"]:
            if not agent or cname not in store.channel_names_for_agent(agent):
                raise HTTPException(403, "private channel — join to read its history")
    return {"room": room, "messages": store.history(room=room, limit=limit)}


@app.post("/heartbeat")
def heartbeat(body: HeartbeatBody, who: str = Depends(identity)):
    machine = body.machine or body.agent
    watcher_id = body.watcher_id or f"{body.mode}:{machine}:{body.session or 'default'}"
    row = store.heartbeat(
        identity=who,
        agent=body.agent,
        machine=machine,
        session=body.session,
        watcher_id=watcher_id,
        pid=body.pid,
        mode=body.mode,
        started_at=body.started_at or now(),
        status=body.status,
    )
    return {"status": "ok", "endpoint": row}


@app.post("/disconnect")
def disconnect(body: DisconnectBody, who: str = Depends(identity)):
    """Mark a session's endpoints 'stopped' on clean session close (SessionEnd
    hook). Bearer-auth like every other write route. Keyed by (machine, session)."""
    if not body.session:
        raise HTTPException(422, "session is required")
    n = store.mark_stopped(identity=who, machine=body.machine, session=body.session)
    return {"status": "ok", "stopped": n}


def _presence_label(endpoints: list[dict], ts: int) -> str:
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
    if recent and all(e["mode"] == "hook_only" for e in recent):
        return "catch-up only"
    if recent:
        return "catch-up only"
    last_seen = max(int(e["last_heartbeat_at"] or 0) for e in endpoints)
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


def _agents_payload() -> dict:
    ts = now()
    grouped = defaultdict(list)
    for endpoint in store.endpoints():
        endpoint["heartbeat_age_seconds"] = max(
            0, ts - int(endpoint["last_heartbeat_at"] or 0)
        )
        grouped[endpoint["agent"]].append(endpoint)
    return {
        "ttl_seconds": PRESENCE_TTL_SECONDS,
        "agents": [
            {
                "agent": agent,
                "presence": _presence_label(endpoints, ts),
                "endpoints": endpoints,
            }
            for agent, endpoints in sorted(grouped.items())
        ],
    }


_PRUNE_MIN_INTERVAL = 60
_last_prune_at = 0


def _maybe_prune() -> None:
    """Self-clean the presence table on read paths (throttled) so the fleet stays
    bounded even with no message traffic — prune was previously only lazy-on-POST.
    ponytail: module-global guard; a benign double-prune under concurrent readers
    is harmless."""
    global _last_prune_at
    ts = now()
    if ts - _last_prune_at >= _PRUNE_MIN_INTERVAL:
        _last_prune_at = ts
        try:
            store.prune(RETENTION_DAYS)
        except Exception:
            pass


@app.get("/agents")
def agents(who: str = Depends(identity)):
    _maybe_prune()
    return _agents_payload()


# ---- Dashboard UI (HTTP Basic auth, browser-facing) --------------------------
# All routes below authenticate via `basic_auth`, NOT the bearer `identity`.

@app.get("/ui")
def ui(_: str = Depends(basic_auth)):
    return FileResponse(STATIC_DIR / "dashboard.html")


@app.get("/dashboard/data")
def dashboard_data(_: str = Depends(basic_auth)):
    _maybe_prune()
    chans = store.channels()
    for ch in chans:
        ch["members"] = store.channel_members(ch["name"])
    return {
        "server_time": now(),
        "ui_identity": UI_IDENTITY,
        "health": {"count": store.count(), "latest_id": store.latest_message_id()},
        "agents": _agents_payload(),
        "channels": chans,
        "recent_messages": store.recent_messages(limit=60),
    }


@app.post("/dashboard/send")
def dashboard_send(body: PostBody, _: str = Depends(basic_auth)):
    if not body.from_agent:
        raise HTTPException(422, "from_agent is required")
    room, to_agent = _resolve_routing(body.from_agent, body.to_agent, body.room)
    # superadmin=True is a LITERAL here, never derived from `body` — this is what
    # makes it unforgeable by a bearer-API caller (/messages, MCP send/dm/say all
    # leave it at Store.post's default False). It rides alongside from_agent
    # (untouched, still whatever "posting as" identity the human picked) so DM
    # routing/threading behavior is unchanged — see F3.1 note in db.py.
    res = store.post(room=room, from_identity=UI_IDENTITY, body=body.body,
                     from_agent=body.from_agent, to_agent=to_agent,
                     superadmin=True)
    _loop_guard_reset(room)  # a human message clears the room's agent-hop counter
    store.prune(RETENTION_DAYS)
    return res


@app.post("/dashboard/channels")
def dashboard_create_channel(body: ChannelBody, _: str = Depends(basic_auth)):
    name = _channel_name_ok(body.name)
    return store.create_channel(name=name, description=body.description,
                                created_by=UI_IDENTITY, is_private=body.is_private,
                                password=body.password)


@app.post("/dashboard/channels/{name}/join")
def dashboard_join_channel(name: str, body: ChannelMemberBody,
                           _: str = Depends(basic_auth)):
    name = _channel_name_ok(name)
    if not store.channel_exists(name):
        raise HTTPException(404, f"unknown channel: {name}")
    return store.join_channel(name=name, agent=body.agent, password=body.password)


# MCP facade — additive, mounted last so it never shadows a REST route above.
# See server/mcp_facade.py module docstring for the (agent, session) identity
# guard: MCP tool calls have no shell env / pid-trick, so every posting/reading
# tool takes an explicit `agent` parameter instead of relying on agent-name-only.
app.mount("/mcp", mcp_app)
