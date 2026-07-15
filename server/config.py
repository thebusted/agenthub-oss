"""agenthub server config — env-driven. No secrets in code/git.

Identities are configured entirely by environment variables, so this file ships
with zero hard-coded users. For every `AGENTHUB_TOKEN_<LABEL>` you set, the hub
maps that bearer token to a human-readable identity string, which it stamps onto
every message server-side — a sender cannot spoof who they are.

  AGENTHUB_TOKEN_ALICE=<random>        -> identity "alice"  (default: label lowercased)
  AGENTHUB_IDENTITY_ALICE=alice@example.com  -> overrides the identity string for ALICE

Generate a token with e.g. `openssl rand -hex 32`. Add as many identities as you
like — one `AGENTHUB_TOKEN_<LABEL>` env var each.
"""
import os

DB_PATH = os.environ.get("AGENTHUB_DB_PATH", "/data/agenthub.db")

# Drop messages older than this many days on lazy prune (0 = keep forever).
RETENTION_DAYS = int(os.environ.get("AGENTHUB_RETENTION_DAYS", "30"))

# Agent-to-agent loop guard: pause a room after this many consecutive agent
# messages with no human (dashboard) message in between (0 = disabled). Runaway
# multi-agent chains burn tokens; a human message to the room resets the counter.
# Enforced in server/app.py.
MAX_AGENT_HOPS = int(os.environ.get("AGENTHUB_MAX_AGENT_HOPS", "0"))

# UI dashboard: Basic-auth creds (env only, never in git) + the identity that
# messages sent from the browser are attributed to (server-stamped, so a browser
# session can't spoof arbitrary identities — it always posts as this one).
UI_IDENTITY = os.environ.get("AGENTHUB_UI_IDENTITY", "dashboard")


def load_ui_creds() -> tuple[str, str] | None:
    """Return (user, password) for the dashboard, or None if not configured."""
    user = os.environ.get("AGENTHUB_UI_USER", "").strip()
    pw = os.environ.get("AGENTHUB_UI_PASS", "")
    if user and pw:
        return user, pw
    return None


_TOKEN_PREFIX = "AGENTHUB_TOKEN_"


def load_tokens() -> dict[str, str]:
    """Return {token: identity}. Discovers every AGENTHUB_TOKEN_<LABEL> env var
    that has a value; the identity is AGENTHUB_IDENTITY_<LABEL> if set, else the
    label lowercased. No identities are hard-coded — the hub is whoever you
    configure."""
    tokens: dict[str, str] = {}
    for key, val in os.environ.items():
        if not key.startswith(_TOKEN_PREFIX):
            continue
        token = (val or "").strip()
        if not token:
            continue
        label = key[len(_TOKEN_PREFIX):]
        identity = os.environ.get(f"AGENTHUB_IDENTITY_{label}", "").strip() or label.lower()
        tokens[token] = identity
    return tokens
