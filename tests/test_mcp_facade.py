#!/usr/bin/env python3
"""Real MCP-client round-trip for the agenthub facade (server/mcp_facade.py).

Driven by tests/test_mcp_facade.sh (boots uvicorn with test tokens + a temp
sqlite db). Connects with fastmcp.Client over streamable-http — the same
transport a real MCP client (e.g. Claude Code) uses — not a raw curl smoke
(a
curl smoke against /inbox?agent= would prove the REST layer, not the facade).

Exercises the (agent, session) identity guard specifically: two different
Bearer identities, explicit `agent` labels on every posting/reading tool, the
documented "same bare label = collision" contract, and that a distinct label
fixes it immediately.
"""
import asyncio
import json
import os
import urllib.request

from fastmcp import Client

URL = os.environ["AGENTHUB_MCP_URL"]
TOKEN_A = os.environ["AGENTHUB_TOKEN_A"]  # identity alice@example.com
TOKEN_B = os.environ["AGENTHUB_TOKEN_B"]  # identity bob@example.com
REST_BASE = URL.rsplit("/mcp/", 1)[0]


def client(token: str) -> Client:
    return Client(URL, auth=token)


def rest(method: str, path: str, token: str, body: dict | None = None) -> dict:
    """Raw REST call for setup steps the facade deliberately doesn't expose
    (channel create/join are channel-admin, not send/receive — out of task
    scope). Also doubles as "the REST layer is untouched" evidence."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        REST_BASE + path, method=method, data=data,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    return json.loads(urllib.request.urlopen(req, timeout=5).read())


async def call(c: Client, tool: str, **kwargs):
    async with c:
        res = await c.call_tool(tool, kwargs)
    return res.data


async def expect_error(coro, needle: str, label: str) -> None:
    try:
        await coro
    except Exception as e:  # noqa: BLE001 - test helper, want any failure text
        if needle.lower() not in str(e).lower():
            raise AssertionError(f"{label}: wrong error text: {e}") from e
        print(f"ok   {label}: correctly rejected ({e})")
        return
    raise AssertionError(f"{label}: expected an error, got a result")


async def main() -> None:
    a = client(TOKEN_A)
    b = client(TOKEN_B)

    # 1. tool list
    async with a:
        tools = sorted(t.name for t in await a.list_tools())
    expected = {"agents", "dm", "inbox", "say", "send", "whoami"}
    missing = expected - set(tools)
    assert not missing, f"missing tools: {missing}"
    print(f"ok   tools listed: {tools}")

    # 2. whoami — bearer-derived identity, no agent supplied
    who_a = await call(a, "whoami")
    assert who_a["identity"] == "alice@example.com", who_a
    print(f"ok   whoami (A, no agent): {who_a}")

    # 2b. setup: room 'all' is opt-in (channel-membership gated, Phase 2 —
    # server/db.py Store.inbox_for_agent) AND channel membership is
    # session-scoped (SF2 — GC'd on the next prune() unless the agent has a
    # live endpoint), so heartbeat every label first, then join. Channel admin
    # + heartbeat are REST-only (facade deliberately doesn't expose them — out
    # of task scope), which also doubles as proof the REST layer still works
    # untouched alongside the facade.
    labels = (
        "server.bob.mcp-test-A", "laptop.alice.mcp-test-B",
        "SHARED.label", "SHARED.label.session2",
    )
    for label in labels:
        rest("POST", "/heartbeat", TOKEN_A, {
            "agent": label, "machine": "testbox", "session": f"setup-{label}",
            "watcher_id": f"hb-setup-{label}", "pid": 1, "mode": "hook_only",
            "started_at": 1700000000, "status": "watching",
        })
    rest("POST", "/channels", TOKEN_A, {"name": "all"})
    for label in labels:
        rest("POST", "/channels/all/join", TOKEN_A, {"agent": label})
    print("ok   setup: channel 'all' created + test agent labels heartbeat'd + joined")

    # 3. send as agent server.bob.mcp-test-A (room explicitly required — no auto-all)
    sent = await call(a, "send", body="hello from MCP A", agent="server.bob.mcp-test-A", room="all")
    assert "id" in sent, sent
    print(f"ok   send (A -> room all): {sent}")

    # 4. inbox as a DIFFERENT agent label sees it
    inb_b = await call(b, "inbox", agent="laptop.alice.mcp-test-B")
    bodies = [m["body"] for m in inb_b["messages"]]
    assert "hello from MCP A" in bodies, inb_b
    print(f"ok   inbox (B, distinct agent) sees A's broadcast: {inb_b}")

    # 5. own-message exclusion: A polling its OWN agent label doesn't see it back
    inb_a_self = await call(a, "inbox", agent="server.bob.mcp-test-A")
    bodies_self = [m["body"] for m in inb_a_self["messages"]]
    assert "hello from MCP A" not in bodies_self, inb_a_self
    print(f"ok   inbox (A, same agent) excludes own message: {inb_a_self}")

    # 6. THE identity guard — two DIFFERENT MCP callers (different bearer
    # identities, i.e. different Claude Code accounts/sessions) using the SAME
    # bare agent label DO collide. This is the documented contract, not a new
    # bug: `agent` is the exclusion + routing key (server/db.py inbox_for_agent
    # excludes by from_agent), so two callers sharing one label look like one
    # sender — exactly the shared-label collision the facade guards against.
    await call(a, "send", body="collision probe", agent="SHARED.label", room="all")
    inb_shared_same_label = await call(b, "inbox", agent="SHARED.label")
    bodies_shared = [m["body"] for m in inb_shared_same_label["messages"]]
    assert "collision probe" not in bodies_shared, (
        f"expected same-label collision (own-message exclusion hides it) — got {inb_shared_same_label}"
    )
    print(
        "ok   same bare agent label used by 2 callers collides as documented "
        "(own-message exclusion hides the message) — proves the facade does "
        "NOT invent per-connection identity; caller must pass distinct labels"
    )

    # 6b. ... and giving the SECOND caller a DISTINCT label fixes it immediately
    inb_distinct = await call(b, "inbox", agent="SHARED.label.session2")
    bodies_distinct = [m["body"] for m in inb_distinct["messages"]]
    assert "collision probe" in bodies_distinct, inb_distinct
    print(f"ok   distinct agent label for the 2nd caller receives it: {inb_distinct}")

    # 7. dm is retired (server/mcp_facade.py `dm` stub always raises "dm is
    # removed") — its replacement is a channel + `invite`. Confirm the stub
    # error, then exercise the actual replacement path: A creates a channel,
    # invites B in, says something, B receives it.
    await expect_error(
        call(a, "dm", to_agent="laptop.alice.mcp-test-B", body="dm hello",
             agent="server.bob.mcp-test-A"),
        "removed", "dm tool is a retired stub",
    )
    rest("POST", "/channels", TOKEN_A, {"name": "mcp-test-dm"})
    rest("POST", "/channels/mcp-test-dm/join", TOKEN_A, {"agent": "server.bob.mcp-test-A"})
    inv_res = await call(
        a, "invite", to_agent="laptop.alice.mcp-test-B", channel="mcp-test-dm",
        agent="server.bob.mcp-test-A",
    )
    assert inv_res.get("agent") == "laptop.alice.mcp-test-B", inv_res
    say_dm_res = await call(
        a, "say", channel="mcp-test-dm", body="dm hello", agent="server.bob.mcp-test-A"
    )
    assert "id" in say_dm_res, say_dm_res
    inb_b2 = await call(b, "inbox", agent="laptop.alice.mcp-test-B")
    dm_bodies = [m["body"] for m in inb_b2["messages"]]
    assert "dm hello" in dm_bodies, inb_b2
    print(f"ok   dm retired -> channel+invite replacement delivers A->B: {inb_b2}")

    # 8. say — channel must exist first (REST POST /channels; the facade
    # deliberately does not expose channel-admin tools, out of task scope)
    rest("POST", "/channels", TOKEN_A, {"name": "mcp-test-chan"})
    say_res = await call(
        a, "say", channel="mcp-test-chan", body="say hello", agent="server.bob.mcp-test-A"
    )
    assert "id" in say_res, say_res
    print(f"ok   say posted to channel.mcp-test-chan: {say_res}")

    # 9. agents() presence view — read-only, no agent needed
    ag = await call(a, "agents")
    assert "agents" in ag, ag
    print(f"ok   agents() presence view: {ag}")

    # 10. validation errors surface clearly (room supplied so the agent check is
    # what actually fires — not masked by the now-required room argument)
    await expect_error(call(a, "send", body="x", agent="", room="all"), "agent", "empty agent rejected")
    await expect_error(
        call(a, "send", body="x", agent="bad room name!", room="all"), "agent", "bad-charset agent rejected"
    )
    # 10b. room is required — omitting it is itself an error (no auto-all for MCP callers)
    await expect_error(
        call(a, "send", body="x", agent="server.bob.mcp-test-A"), "room", "missing room rejected"
    )

    # 11. auth: bad bearer token rejected
    bad = client("totally-wrong-token")
    await expect_error(call(bad, "whoami"), "invalid token", "bad bearer token rejected")

    print("\nALL CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
