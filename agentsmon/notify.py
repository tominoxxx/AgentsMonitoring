"""Outbound notice for the things a dashboard cannot tell you: it is not on screen.

A monitor nobody is looking at is a log file with extra steps. The failures this package
exists to catch — a supervisor that stopped running, an agent that is alive but refusing
work — are exactly the ones discovered hours late, because the only place they showed was
a page in a closed tab.

Telegram is used because the machine already talks to its owner there. No new credential
is introduced: ``token_file`` may point straight at the existing bridge config, and the
token is read at send time and never copied into agentsmon's own config or state.

Nothing here retries. A notice that failed to send is dropped and the next transition will
say the current truth anyway; a retry loop on an alerting path is how one outage becomes a
flood of duplicate messages.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.telegram.org/bot{token}/sendMessage"
TIMEOUT = 10


def _read_token(spec: dict) -> str | None:
    """Literal ``token`` wins; otherwise ``token_file`` — raw text, or JSON with a "token" key
    (which is what the agent2telegram config already is)."""
    token = (spec.get("token") or "").strip()
    if token:
        return token
    path = spec.get("token_file")
    if not path:
        return None
    try:
        raw = Path(path).expanduser().read_text("utf-8").strip()
    except OSError:
        return None
    if raw.startswith("{"):
        try:
            return (json.loads(raw).get("token") or "").strip() or None
        except ValueError:
            return None
    return raw or None


def _read_chat_id(spec: dict) -> int | None:
    """Explicit ``chat_id``, else the first allowed user in the bridge config the token came from —
    the owner is already identified there and duplicating the id invites it to drift."""
    if spec.get("chat_id") not in (None, ""):
        try:
            return int(spec["chat_id"])
        except (TypeError, ValueError):
            return None
    path = spec.get("token_file")
    if not path:
        return None
    try:
        data = json.loads(Path(path).expanduser().read_text("utf-8"))
    except (OSError, ValueError):
        return None
    ids = data.get("allowed_user_ids") or []
    return int(ids[0]) if ids else None


def send(cfg: dict, text: str) -> bool:
    """Deliver one notice. Returns whether it was accepted; never raises."""
    spec = ((cfg.get("notify") or {}).get("telegram") or {})
    if not spec.get("enabled", False):
        return False
    token, chat_id = _read_token(spec), _read_chat_id(spec)
    if not token or chat_id is None:
        return False
    payload = json.dumps({"chat_id": chat_id, "text": text[:4000],
                          "disable_notification": bool(spec.get("quiet", False))}).encode()
    request = urllib.request.Request(API.format(token=token), data=payload,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False
