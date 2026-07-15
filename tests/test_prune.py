#!/usr/bin/env python3
"""Unit checks for the presence-prune + disconnect changes (no server needed).
Run: python3 tests/test_prune.py"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from server.db import ENDPOINT_STALE_SECONDS, Store, now  # noqa: E402


def _mk(s, agent, machine, session, wid, status="watching"):
    s.heartbeat(identity="tok", agent=agent, machine=machine, session=session,
                watcher_id=wid, pid=1, mode="monitor_watch",
                started_at=now(), status=status)


def _age(s, wid, seconds):
    with s._conn() as c:
        c.execute("UPDATE endpoints SET last_heartbeat_at=? WHERE watcher_id=?",
                  (now() - seconds, wid))


def main():
    d = tempfile.mkdtemp()
    s = Store(os.path.join(d, "t.db"))

    _mk(s, "A", "M", "s1", "w1")                                  # fresh -> survive
    _mk(s, "B", "M", "s2", "w2"); _age(s, "w2", ENDPOINT_STALE_SECONDS + 60)  # stale -> gone
    _mk(s, "C", "M", "s3", "w3", status="stopped")               # stopped -> gone now
    assert {e["watcher_id"] for e in s.endpoints()} == {"w1", "w2", "w3"}

    s.prune(30)
    got = {e["watcher_id"] for e in s.endpoints()}
    assert got == {"w1"}, f"prune should keep only the fresh endpoint, got {got}"

    # mark_stopped scoped to (identity, machine, session) -> next prune drops it
    _mk(s, "D", "M", "s4", "w4")
    assert s.mark_stopped(identity="tok", machine="M", session="s4") == 1
    row = next(e for e in s.endpoints() if e["watcher_id"] == "w4")
    assert row["status"] == "stopped", row["status"]
    s.prune(30)
    assert not any(e["watcher_id"] == "w4" for e in s.endpoints())

    # wrong identity must NOT stop another owner's endpoint (blast-radius guard)
    _mk(s, "F", "M", "s6", "w6")
    assert s.mark_stopped(identity="other", machine="M", session="s6") == 0
    assert next(e for e in s.endpoints() if e["watcher_id"] == "w6")["status"] == "watching"

    # empty session = no-op (never mass-stops)
    _mk(s, "E", "M", "", "w5")
    assert s.mark_stopped(identity="tok", machine="M", session="") == 0
    assert any(e["watcher_id"] == "w5" for e in s.endpoints())

    # message retention: old dropped / fresh kept; endpoints still prune at retention<=0
    old = s.post(room="all", from_identity="tok", body="old")
    fresh = s.post(room="all", from_identity="tok", body="fresh")
    with s._conn() as c:
        c.execute("UPDATE messages SET created_at=? WHERE id=?",
                  (now() - 31 * 86400, old["id"]))
    _mk(s, "G", "M", "s7", "w7", status="stopped")
    assert s.prune(0) == 0                         # retention<=0: keep ALL messages
    ids = {m["id"] for m in s.recent_messages(limit=50)}
    assert old["id"] in ids and fresh["id"] in ids, "retention<=0 must keep messages"
    assert not any(e["watcher_id"] == "w7" for e in s.endpoints()), \
        "endpoints prune even at retention<=0"
    assert s.prune(30) == 1                         # 30d: drop only the old one
    ids = {m["id"] for m in s.recent_messages(limit=50)}
    assert old["id"] not in ids and fresh["id"] in ids, "30d retention drops only the old message"

    print("test_prune: ALL PASS")


if __name__ == "__main__":
    main()
