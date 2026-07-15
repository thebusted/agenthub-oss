# ponytail: one check for _pick's preference ordering (the delegate-routing bug —
# a live-watching session must beat a catch-up-only base label on a substring match).
import importlib.util, os, sys
from importlib.machinery import SourceFileLoader

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)  # so cli/agenthub can `import agenthub_client`
loader = SourceFileLoader("agenthub_cli", os.path.join(ROOT, "cli", "agenthub"))  # no .py ext
spec = importlib.util.spec_from_loader(loader.name, loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
_pick = m._pick

TTL = 60


def row(agent, mode, age):
    return {"agent": agent, "endpoints": [{"mode": mode, "heartbeat_age_seconds": age}]}


# the bug: base namespace (hook_only) matched alongside a live-watching session.
rows = [
    row("laptop.alice", "hook_only", 5),                 # online, catch-up only
    row("laptop.alice.s4ecc7e55", "monitor_watch", 5),   # online, live watching
]
assert _pick(rows, TTL, "laptop") == ("laptop.alice.s4ecc7e55", True), "watching-now must win over hook_only"

# exact match wins over everything
rows2 = [row("laptop.alice.s4ecc7e55", "monitor_watch", 5), row("server.bob", "hook_only", 5)]
assert _pick(rows2, TTL, "server.bob") == ("server.bob", True), "exact match wins"

# no watcher: fall back to any online
rows3 = [row("server.bob", "hook_only", 5), row("server.bob.cobble", "hook_only", 999)]
assert _pick(rows3, TTL, "server")[0] == "server.bob", "prefer online when no watcher"

# stale monitor_watch (heartbeat past ttl) is NOT 'watching' — falls to first online
rows4 = [row("X.base", "hook_only", 5), row("X.dead", "monitor_watch", 999)]
assert _pick(rows4, TTL, "X") == ("X.base", True), "stale monitor_watch != watching"

# no match
assert _pick(rows, TTL, "nope") == (None, None), "no substring match -> (None, None)"

print("test_pick OK")
