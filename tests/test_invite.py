#!/usr/bin/env python3
"""Unit checks for invite (password-bypass join) + channel-member GC (no server).
Run: python3 tests/test_invite.py"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from server.db import ENDPOINT_STALE_SECONDS, ChannelAuthError, Store, now  # noqa: E402


def _hb(s, agent):
    s.heartbeat(identity="tok", agent=agent, machine="m", session=agent,
                watcher_id=f"w:{agent}", pid=1, mode="monitor_watch",
                started_at=now(), status="watching")


def _age_endpoint(s, agent, seconds):
    with s._conn() as c:
        c.execute("UPDATE endpoints SET last_heartbeat_at=? WHERE agent=?",
                  (now() - seconds, agent))


def main():
    with tempfile.TemporaryDirectory() as d:
        s = Store(os.path.join(d, "t.db"))

        # --- R2: invite bypasses the private-channel password -----------------
        s.create_channel(name="secret", description="", created_by="A",
                         is_private=True, password="hunter2")
        s.join_channel(name="secret", agent="A", password="hunter2")   # inviter joins
        # a wrong password is still rejected for a normal join
        try:
            s.join_channel(name="secret", agent="X", password="nope")
            raise AssertionError("wrong password should have been rejected")
        except ChannelAuthError:
            pass
        # invite path: no password, still lands B as a member
        s.join_channel(name="secret", agent="B", bypass_password=True)
        members = {m["agent"] for m in s.channel_members("secret")}
        assert members == {"A", "B"}, f"expected A,B got {members}"
        assert "secret" in s.channel_names_for_agent("B"), "B not a member after invite"

        # --- R4: channel-member GC drops rows with no endpoint ----------------
        # A + B have joined 'secret'. Give only A a live endpoint.
        _hb(s, "A")
        # B has no endpoint (dead/ephemeral session) -> prune should GC B's membership.
        s.prune(retention_days=0)
        members = {m["agent"] for m in s.channel_members("secret")}
        assert members == {"A"}, f"GC should keep only A (live endpoint), got {members}"

        # A stays while its endpoint is fresh; goes once the endpoint is stale.
        _age_endpoint(s, "A", ENDPOINT_STALE_SECONDS + 10)
        s.prune(retention_days=0)
        members = {m["agent"] for m in s.channel_members("secret")}
        assert members == set(), f"stale A should be GC'd too, got {members}"

    print("test_invite: ALL PASS")


if __name__ == "__main__":
    main()
