"""agenthub store — SQLite append-only message log + cursor-based inbox.

agenthub stores plaintext message bodies: they are coordination text that the
receiving agent must read, and they land in the agent transcript anyway.
`from_identity` is stamped server-side from the bearer token, so the sender
cannot lie about who they are. Secrets must NOT go here — use an end-to-end
encrypted store for anything sensitive.
"""
import hashlib
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

# Presence rows never expire on their own — every session is a new endpoint row
# and a dead session's row lingers forever, so the /agents list + dashboard fleet
# grow unbounded. A session that closes cleanly (SessionEnd hook marks its
# endpoints 'stopped') is dropped on the next prune; one that vanished without a
# clean close goes stale and is dropped after this many seconds, keeping the fleet
# bounded to live sessions.
# ponytail: 30 min fixed — one constant to tune.
ENDPOINT_STALE_SECONDS = 1800

# Per-channel summary cap: a small blob agents write/read as a context-compaction
# handoff instead of replaying full scrollback at session start.
MAX_SUMMARY_CHARS = 2000


class ChannelAuthError(Exception):
    """Joining a private channel with a missing/wrong password."""


def _hash_password(password: str, salt: str) -> str:
    return hashlib.sha256((salt + password).encode()).hexdigest()

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  room          TEXT NOT NULL,
  from_identity TEXT NOT NULL,
  from_agent    TEXT NOT NULL DEFAULT '',
  to_agent      TEXT NOT NULL DEFAULT '',
  body          TEXT NOT NULL,
  created_at    INTEGER NOT NULL,
  superadmin    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_messages_room_id ON messages(room, id);

CREATE TABLE IF NOT EXISTS channels (
  name          TEXT PRIMARY KEY,
  description   TEXT DEFAULT '',
  created_by    TEXT,
  created_at    INT,
  is_private    INTEGER NOT NULL DEFAULT 0,
  password_hash TEXT NOT NULL DEFAULT '',
  salt          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS channel_members (
  channel   TEXT,
  agent     TEXT,
  joined_at INT,
  PRIMARY KEY(channel, agent)
);

CREATE TABLE IF NOT EXISTS channel_summaries (
  channel    TEXT PRIMARY KEY,
  summary    TEXT NOT NULL DEFAULT '',
  updated_by TEXT NOT NULL DEFAULT '',
  updated_at INT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS endpoints (
  id                   INTEGER PRIMARY KEY AUTOINCREMENT,
  agent                TEXT NOT NULL,
  identity             TEXT NOT NULL,
  machine              TEXT NOT NULL,
  session              TEXT NOT NULL DEFAULT '',
  watcher_id           TEXT NOT NULL,
  pid                  INTEGER NOT NULL DEFAULT 0,
  mode                 TEXT NOT NULL,
  started_at           INTEGER NOT NULL,
  last_heartbeat_at    INTEGER NOT NULL,
  last_poll_success_at INTEGER,
  status               TEXT NOT NULL,
  UNIQUE(identity, agent, machine, session, watcher_id)
);
CREATE INDEX IF NOT EXISTS idx_endpoints_agent ON endpoints(agent);
CREATE INDEX IF NOT EXISTS idx_endpoints_heartbeat ON endpoints(last_heartbeat_at);
"""

MSG_COLS = "id, room, from_identity, from_agent, to_agent, body, created_at, superadmin"
ENDPOINT_COLS = (
    "id, agent, identity, machine, session, watcher_id, pid, mode, started_at, "
    "last_heartbeat_at, last_poll_success_at, status"
)


def now() -> int:
    return int(time.time())


class Store:
    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)
            self._migrate(c)
            self._seed_general(c)

    def _migrate(self, c):
        message_cols = {
            row["name"] for row in c.execute("PRAGMA table_info(messages)").fetchall()
        }
        if "to_agent" not in message_cols:
            c.execute(
                "ALTER TABLE messages "
                "ADD COLUMN to_agent TEXT NOT NULL DEFAULT ''"
            )
        if "superadmin" not in message_cols:
            # server-stamped human/dashboard marker (F3.1) — never settable by a
            # bearer-API caller's request body, only ever passed literally by
            # server/app.py::dashboard_send. 0/1, defaults 0 for every existing
            # + normal-agent row.
            c.execute(
                "ALTER TABLE messages "
                "ADD COLUMN superadmin INTEGER NOT NULL DEFAULT 0"
            )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_to_agent_id "
            "ON messages(to_agent, id)"
        )
        channel_cols = {
            row["name"] for row in c.execute("PRAGMA table_info(channels)").fetchall()
        }
        for col, ddl in (
            ("is_private", "INTEGER NOT NULL DEFAULT 0"),
            ("password_hash", "TEXT NOT NULL DEFAULT ''"),
            ("salt", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in channel_cols:
                c.execute(f"ALTER TABLE channels ADD COLUMN {col} {ddl}")

    def _seed_general(self, c):
        """#general = the default channel every session auto-joins (Slack model)."""
        c.execute(
            "INSERT OR IGNORE INTO channels("
            "name, description, created_by, created_at, is_private, password_hash, salt"
            ") VALUES ('general', 'default channel — everyone joins on entry', "
            "'system', ?, 0, '', '')",
            (now(),),
        )

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def post(self, *, room, from_identity, body, from_agent="", to_agent="",
              superadmin=False):
        """Append a message. Returns {id, created_at}.

        superadmin: server-stamped only — pass True ONLY from a route the
        caller cannot influence (server/app.py::dashboard_send). Every bearer
        (agent/CLI/MCP) call site leaves this at its default False."""
        ts = now()
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO messages("
                "room, from_identity, from_agent, to_agent, body, created_at, superadmin"
                ") VALUES (?,?,?,?,?,?,?)",
                (room, from_identity, from_agent, to_agent, body, ts,
                 int(bool(superadmin))),
            )
            mid = cur.lastrowid
        return {"id": mid, "created_at": ts}

    def inbox(self, *, since, rooms, limit=200, exclude_agent=""):
        """Messages with id > since whose room is in `rooms`, ordered by id.
        Optionally drop messages this agent sent itself (exclude_agent).
        Returns {messages: [...], cursor: <max id seen>}."""
        rooms = [r for r in (rooms or []) if r]
        if not rooms:
            return {"messages": [], "cursor": since}
        placeholders = ",".join("?" for _ in rooms)
        params = [since, *rooms]
        sql = (
            f"SELECT {MSG_COLS} FROM messages "
            f"WHERE id > ? AND room IN ({placeholders}) "
        )
        if exclude_agent:
            sql += "AND from_agent <> ? "
            params.append(exclude_agent)
        sql += "ORDER BY id ASC LIMIT ?"
        params.append(limit)
        with self._conn() as c:
            rows = [dict(r) for r in c.execute(sql, params).fetchall()]
        cursor = rows[-1]["id"] if rows else since
        return {"messages": rows, "cursor": cursor}

    def inbox_for_agent(self, *, since, agent, limit=200) -> dict:
        """Messages visible to `agent`: joined channels + addressed (DM or 1-n multicast).
        NO implicit broadcast (Phase 2): room 'all' is delivered ONLY if the agent opted
        in by joining the 'all' channel. `to_agent` is one agent OR a comma list of
        recipients; match membership with comma sentinels so "X" != "X2" (labels have no ',')."""
        channels = self.channel_names_for_agent(agent)
        visible_rooms = [f"channel.{name}" for name in channels]
        if "all" in channels:            # broadcast is opt-in now: join channel 'all' to receive room 'all'
            visible_rooms.append("all")
        clauses = []
        params: list = [since]
        if visible_rooms:                # may be empty -> 'room IN ()' is invalid SQL, so skip it
            placeholders = ",".join("?" for _ in visible_rooms)
            clauses.append(f"room IN ({placeholders})")
            params.extend(visible_rooms)
        clauses.append("(','||to_agent||',') LIKE ?")
        params.append(f"%,{agent},%")
        params.append(agent)             # from_agent <> ?  (drop own messages)
        params.append(limit)
        sql = (
            f"SELECT {MSG_COLS} FROM messages "
            f"WHERE id > ? AND ({' OR '.join(clauses)}) AND from_agent <> ? "
            "ORDER BY id ASC LIMIT ?"
        )
        with self._conn() as c:
            rows = [dict(r) for r in c.execute(sql, params).fetchall()]
        cursor = rows[-1]["id"] if rows else since
        return {"messages": rows, "cursor": cursor}

    def recent_messages(self, *, limit=50):
        """Most-recent messages across ALL rooms (dashboard feed), oldest→newest."""
        with self._conn() as c:
            rows = c.execute(
                f"SELECT {MSG_COLS} FROM messages ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def history(self, *, room, limit=50):
        with self._conn() as c:
            rows = c.execute(
                f"SELECT {MSG_COLS} FROM messages WHERE room=? ORDER BY id DESC LIMIT ?",
                (room, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def prune(self, retention_days: int) -> int:
        """Drop old messages (retention_days) and bound the presence table:
        'stopped' endpoints (clean session close) go at once, and endpoints not
        seen within ENDPOINT_STALE_SECONDS (crash / no clean close) are dropped —
        otherwise the /agents fleet grows unbounded. Returns messages deleted."""
        with self._conn() as c:
            c.execute(
                "DELETE FROM endpoints WHERE status='stopped' OR last_heartbeat_at < ?",
                (now() - ENDPOINT_STALE_SECONDS,))
            # SF2: with ephemeral per-session labels, a channel_members row whose agent
            # no longer has ANY endpoint is a dead session's leftover. GC it so rosters
            # (#general especially) stay bounded. Runs AFTER the endpoint delete above so
            # crash-died (stale) and clean-closed (stopped) sessions are caught the same
            # pass. Membership is thus session-scoped; a restarted session re-joins
            # #general (SessionStart) and must be re-invited to private channels.
            c.execute(
                "DELETE FROM channel_members "
                "WHERE agent NOT IN (SELECT DISTINCT agent FROM endpoints)")
            deleted = 0
            if retention_days > 0:
                cutoff = now() - retention_days * 86400
                cur = c.execute("DELETE FROM messages WHERE created_at < ?", (cutoff,))
                deleted = cur.rowcount
            return deleted

    def mark_stopped(self, *, identity: str, machine: str, session: str) -> int:
        """Mark a session's endpoints 'stopped' (SessionEnd hook). Keyed by
        (identity, machine, session) because the hook runs in a different process
        than the watcher and can't reconstruct the pid-based watcher_id. Scoped to
        the caller's own identity (like heartbeat) so a bearer can only stop its
        own endpoints — never another owner's. The next prune drops stopped rows."""
        if not session:
            return 0
        clauses = ["session=?"]
        params: list = [session]
        if identity:
            clauses.append("identity=?"); params.append(identity)
        if machine:
            clauses.append("machine=?"); params.append(machine)
        with self._conn() as c:
            cur = c.execute(
                "UPDATE endpoints SET status='stopped' WHERE " + " AND ".join(clauses),
                params)
            return cur.rowcount

    def count(self) -> int:
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]

    def latest_message_id(self) -> int:
        with self._conn() as c:
            row = c.execute("SELECT COALESCE(MAX(id), 0) AS n FROM messages").fetchone()
            return row["n"]

    def heartbeat(self, *, identity, agent, machine, session, watcher_id, pid,
                  mode, started_at, status) -> dict:
        ts = now()
        with self._conn() as c:
            c.execute(
                "INSERT INTO endpoints("
                "agent, identity, machine, session, watcher_id, pid, mode, "
                "started_at, last_heartbeat_at, status"
                ") VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(identity, agent, machine, session, watcher_id) DO UPDATE SET "
                "pid=excluded.pid, mode=excluded.mode, started_at=excluded.started_at, "
                "last_heartbeat_at=excluded.last_heartbeat_at, status=excluded.status",
                (
                    agent, identity, machine, session, watcher_id, int(pid or 0), mode,
                    int(started_at or ts), ts, status,
                ),
            )
            row = c.execute(
                f"SELECT {ENDPOINT_COLS} FROM endpoints "
                "WHERE identity=? AND agent=? AND machine=? AND session=? AND watcher_id=?",
                (identity, agent, machine, session, watcher_id),
            ).fetchone()
        return dict(row)

    def touch_poll_success(self, *, identity, agent, machine="", session="",
                           watcher_id="") -> None:
        if not agent or not watcher_id:
            return
        ts = now()
        with self._conn() as c:
            params = [ts, identity, agent, watcher_id]
            sql = (
                "UPDATE endpoints SET last_poll_success_at=? "
                "WHERE identity=? AND agent=? AND watcher_id=?"
            )
            if machine:
                sql += " AND machine=?"
                params.append(machine)
            if session:
                sql += " AND session=?"
                params.append(session)
            c.execute(sql, params)

    def endpoints(self) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                f"SELECT {ENDPOINT_COLS} FROM endpoints "
                "ORDER BY agent ASC, last_heartbeat_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def create_channel(self, *, name, description="", created_by="",
                        is_private=False, password=None) -> dict:
        """Create a channel. private → needs a password (stored salted-hashed).
        On an existing channel, only the description updates — privacy/password
        of an existing channel are NOT changed by re-create (create a new one)."""
        ts = now()
        salt = pwd_hash = ""
        if is_private:
            if not password:
                raise ChannelAuthError("private channel requires a password")
            salt = secrets.token_hex(16)
            pwd_hash = _hash_password(password, salt)
        with self._conn() as c:
            c.execute(
                "INSERT INTO channels("
                "name, description, created_by, created_at, is_private, password_hash, salt"
                ") VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET description=excluded.description",
                (name, description, created_by, ts,
                 1 if is_private else 0, pwd_hash, salt),
            )
            row = c.execute(
                "SELECT name, description, created_by, created_at, is_private "
                "FROM channels WHERE name=?",
                (name,),
            ).fetchone()
        return dict(row)

    def channel_exists(self, name) -> bool:
        with self._conn() as c:
            row = c.execute("SELECT 1 FROM channels WHERE name=?", (name,)).fetchone()
        return row is not None

    def channel_meta(self, name) -> dict | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT name, description, is_private, password_hash, salt "
                "FROM channels WHERE name=?",
                (name,),
            ).fetchone()
        return dict(row) if row else None

    def verify_channel_password(self, name, password) -> bool:
        meta = self.channel_meta(name)
        if not meta:
            return False
        if not meta["is_private"]:
            return True                      # public → no password needed
        if not password:
            return False
        return secrets.compare_digest(
            _hash_password(password, meta["salt"]), meta["password_hash"]
        )

    def join_channel(self, *, name, agent, password=None, bypass_password=False) -> dict:
        meta = self.channel_meta(name)
        # bypass_password: an invite (POST /channels/{name}/invite) adds a peer to a
        # private channel without its password — the inviter vouches for them. Grants
        # the invitee read access to the channel's history (membership-gated); intended.
        if (not bypass_password and meta and meta["is_private"]
                and not self.verify_channel_password(name, password)):
            raise ChannelAuthError("wrong or missing channel password")
        ts = now()
        with self._conn() as c:
            c.execute(
                "INSERT INTO channel_members(channel, agent, joined_at) "
                "VALUES (?,?,?) "
                "ON CONFLICT(channel, agent) DO UPDATE SET joined_at=excluded.joined_at",
                (name, agent, ts),
            )
            row = c.execute(
                "SELECT channel, agent, joined_at FROM channel_members "
                "WHERE channel=? AND agent=?",
                (name, agent),
            ).fetchone()
        return dict(row)

    def leave_channel(self, *, name, agent) -> None:
        with self._conn() as c:
            c.execute(
                "DELETE FROM channel_members WHERE channel=? AND agent=?",
                (name, agent),
            )

    def channels(self) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT c.name, c.description, c.is_private, "
                "COUNT(m.agent) AS member_count "
                "FROM channels c "
                "LEFT JOIN channel_members m ON m.channel = c.name "
                "GROUP BY c.name, c.description, c.is_private "
                "ORDER BY c.name ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def channel_members(self, name) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT agent, joined_at FROM channel_members "
                "WHERE channel=? ORDER BY agent ASC",
                (name,),
            ).fetchall()
        return [dict(r) for r in rows]

    def channel_names_for_agent(self, agent) -> list[str]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT channel FROM channel_members "
                "WHERE agent=? ORDER BY channel ASC",
                (agent,),
            ).fetchall()
        return [r["channel"] for r in rows]

    def set_summary(self, *, channel, summary, updated_by="") -> dict:
        """Write a channel's summary blob (capped at MAX_SUMMARY_CHARS). Upsert —
        a channel has at most one summary; a new write replaces the old one."""
        summary = (summary or "").strip()[:MAX_SUMMARY_CHARS]
        ts = now()
        with self._conn() as c:
            c.execute(
                "INSERT INTO channel_summaries(channel, summary, updated_by, updated_at) "
                "VALUES (?,?,?,?) "
                "ON CONFLICT(channel) DO UPDATE SET "
                "summary=excluded.summary, updated_by=excluded.updated_by, "
                "updated_at=excluded.updated_at",
                (channel, summary, updated_by, ts),
            )
        return {"channel": channel, "summary": summary,
                "updated_by": updated_by, "updated_at": ts}

    def get_summary(self, channel) -> dict:
        """Return {channel, summary, updated_by, updated_at}. Empty summary if
        none set yet."""
        with self._conn() as c:
            row = c.execute(
                "SELECT channel, summary, updated_by, updated_at "
                "FROM channel_summaries WHERE channel=?",
                (channel,),
            ).fetchone()
        if row:
            return dict(row)
        return {"channel": channel, "summary": "", "updated_by": "", "updated_at": 0}
