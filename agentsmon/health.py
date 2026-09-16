"""Agent health beyond liveness: can the agent still take work?

Keepalive answers one question — is the process alive. That is not the failure that
actually happens. On 2026-09-10 the Master session ran for five days with its process
alive and its tmux session present, while every single turn came back with

    ■ You've hit your usage limit. … try again at Sep 15th, 2026 7:05 AM.

Nothing noticed, because nothing looked at what the pane said. The dashboard was green
for the whole outage, the bridge kept delivering messages into it, and the first person
to find out was the user, by not getting answers.

So this module reads the one piece of evidence that distinguishes "running" from
"working": the tail of the agent's own pane. It is deliberately conservative — a false
"degraded" that cries wolf is worse than no signal at all — so only unambiguous
provider refusals count, and the matched line is always carried along as evidence so a
human can check the call.

A second, quieter failure lives here too: silent model downgrade. After that same
outage Master came back on a weaker model than it went in with, and nothing compared
the two. An agent may declare ``expected_model`` in the config; a mismatch is reported,
never corrected — picking a model is the user's call, not the supervisor's.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from . import config

#: How much scrollback to read. The refusal banner is reprinted on every attempted turn,
#: so it is always near the bottom; 120 lines is enough to survive a couple of prompts
#: without turning this into a log scraper.
SCROLLBACK_LINES = 120

#: Only unambiguous, provider-emitted refusals. Each entry is (reason, pattern). Order
#: matters: the first match wins and becomes the reported reason.
REFUSALS: list[tuple[str, re.Pattern]] = [
    ("usage_limit", re.compile(r"you'?ve hit your usage limit", re.I)),
    ("usage_limit", re.compile(r"\busage limit (?:reached|exceeded)\b", re.I)),
    ("usage_limit", re.compile(r"\byou have (?:reached|exceeded) your .{0,30}\blimit\b", re.I)),
    ("rate_limit", re.compile(r"\brate[ _-]?limit(?:ed|s)?\b.{0,40}\b(?:retry|try again|wait)\b", re.I)),
    ("quota", re.compile(r"\bquota (?:exceeded|exhausted|depleted)\b", re.I)),
    ("credits", re.compile(r"\b(?:insufficient|out of) (?:credits|balance|funds)\b", re.I)),
    ("credits", re.compile(r"\bpurchase more credits\b", re.I)),
    ("auth", re.compile(r"\b(?:session|token) expired\b.{0,40}\b(?:log ?in|sign ?in|authenticate)\b", re.I)),
    ("auth", re.compile(r"\bplease (?:log ?in|sign ?in|authenticate) again\b", re.I)),
    ("overloaded", re.compile(r"\b(?:service|server|model) (?:is )?overloaded\b", re.I)),
]

#: When a refusal names its own cooldown, show it — "try again at Sep 15th, 2026 7:05 AM"
#: is the single most useful thing in the banner and the reason a human stops guessing.
RESET_AT = re.compile(r"try again (?:at|in|on)\s+([^\n.]{3,60})", re.I)


def pane_text(session: str, tmux_bin: str = "tmux", lines: int = SCROLLBACK_LINES) -> str:
    """The tail of a tmux session's visible pane plus a little scrollback. Empty on failure —
    an unreadable pane is not evidence of anything and must never read as degraded."""
    try:
        r = subprocess.run([tmux_bin, "capture-pane", "-p", "-t", session, "-S", f"-{int(lines)}"],
                           capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def scan(text: str) -> tuple[str, str] | None:
    """First unambiguous refusal in *text* → (reason, the line that matched). None if clean.

    Scans newest-first: an agent that hit a limit and then recovered shows both in the
    scrollback, and only the most recent state is the current one.
    """
    if not text.strip():
        return None
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        for reason, pattern in REFUSALS:
            if pattern.search(stripped):
                return reason, stripped[:300]
    return None


def resets_at(text: str) -> str | None:
    """The cooldown a refusal names, if it names one."""
    m = RESET_AT.search(text or "")
    return m.group(1).strip() if m else None


def check(agent: dict, tmux_bin: str = "tmux", label: str | None = None) -> dict:
    """One agent's health verdict. *label* is the live model tag from ``discover_agents``."""
    name = agent.get("name", "")
    text = pane_text(name, tmux_bin)
    hit = scan(text)
    verdict = {
        "name": name,
        "degraded": hit is not None,
        "reason": hit[0] if hit else None,
        "evidence": hit[1] if hit else None,
        "resets_at": resets_at(text) if hit else None,
        "model": label,
        "expected_model": agent.get("expected_model"),
        "model_mismatch": False,
        "at": int(time.time()),
    }
    expected = agent.get("expected_model")
    if expected and label and expected.strip().lower() != label.strip().lower():
        verdict["model_mismatch"] = True
    return verdict


# --------------------------------------------------------------------------- state


def state_path() -> Path:
    return config.state_dir() / "agent_health.json"


def load_state() -> dict:
    try:
        return json.loads(state_path().read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    try:
        state_path().write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def transitions(previous: dict, verdicts: list[dict]) -> list[tuple[str, dict]]:
    """What changed since the last pass, as (kind, verdict) pairs.

    Only edges are reported, never steady state: a degraded agent must announce itself
    once, not once a minute. ``recovered`` matters as much as ``degraded`` — the reason a
    five-day outage felt endless is that nothing ever said it was over either.
    """
    out = []
    for v in verdicts:
        was = previous.get(v["name"], {})
        if v["degraded"] and was.get("reason") != v["reason"]:
            out.append(("degraded", v))
        elif was.get("degraded") and not v["degraded"]:
            out.append(("recovered", v))
        if v["model_mismatch"] and was.get("model") != v["model"]:
            out.append(("model_mismatch", v))
    return out


def describe(kind: str, v: dict) -> str:
    """One plain line for a human. No markup: this goes to a log and to Telegram alike."""
    name = v["name"]
    if kind == "degraded":
        reason = {
            "usage_limit": "vyčerpaný limit",
            "rate_limit": "rate limit",
            "quota": "vyčerpaná kvóta",
            "credits": "došly kredity",
            "auth": "vypršené přihlášení",
            "overloaded": "přetížená služba",
        }.get(v["reason"], v["reason"] or "neznámý důvod")
        text = f"⚠️ {name}: agent běží, ale odmítá práci — {reason}."
        if v.get("resets_at"):
            text += f" Obnova: {v['resets_at']}."
        if v.get("evidence"):
            text += f"\n{v['evidence']}"
        return text
    if kind == "recovered":
        return f"✅ {name}: agent zase odpovídá."
    if kind == "model_mismatch":
        return (f"⚠️ {name}: běží na modelu {v['model']}, "
                f"očekávaný je {v['expected_model']}. Neměním ho — je to tvoje volba.")
    return f"{name}: {kind}"
