"""Point a bot at a stand-in agent when its own agent cannot work.

``agentsmon.health`` can tell that an agent is alive but refusing every turn. Knowing that and
doing nothing is only half an answer: the messages still go nowhere. This module completes it
by re-pointing the bridge at a second agent until the first one recovers.

The switch is a **restart against a different config**, not a hand-off inside the running
bridge. One bridge process drives one session of one agent kind, and its transcript reader,
its turn-end signalling and its durable state are all built around that; swapping them
underneath a live process would be the interesting kind of bug. A restart also guarantees the
thing a hand-off could not: one bot token is never polled by two processes at once.

Which config the bridge loads is decided by a symlink it already follows, so no unit file and
no root privilege is involved — only `systemctl restart <unit>`, which the operator is granted
for its own units by name.

Two refusals are deliberate:

* The stand-in session must be up and running its agent BEFORE the bot is pointed at it. A
  bridge attached to a missing session is a dead bot, which is strictly worse than a degraded
  one that at least still prints why.
* Nothing here is undone automatically on a flap. The desired route is derived from the
  current health verdict and compared with where the link actually points, so a repeated
  verdict is a no-op rather than a restart every minute.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from . import detect


def _log(msg: str) -> None:
    print(f"{time.strftime('%F %T')} failover: {msg}", flush=True)


def current_target(link: str) -> str:
    """The config file the bridge will load, as a bare name. "" if the link is missing."""
    try:
        return os.path.basename(os.readlink(Path(link).expanduser()))
    except OSError:
        return ""


def point_at(link: str, config_name: str) -> bool:
    """Re-point the config symlink atomically. A half-written link is a dead bot."""
    path = Path(link).expanduser()
    temp = path.with_name(path.name + ".switching")
    try:
        if temp.exists() or temp.is_symlink():
            temp.unlink()
        temp.symlink_to(config_name)
        os.replace(temp, path)
        return True
    except OSError as exc:
        _log(f"could not re-point {path}: {exc}")
        try:
            temp.unlink()
        except OSError:
            pass
        return False


def session_running(name: str, match: str, tmux_bin: str = "tmux") -> bool:
    """Is that tmux session present AND running the agent we expect inside it?"""
    if name not in {s["name"] for s in detect.tmux_sessions()}:
        return False
    if not match:
        return True
    procs, children = detect._proc_table()
    tree = detect._subtree(detect._pane_pids(name), children)
    return any(match in procs.get(pid, "") for pid in tree)


def ensure_session(route: dict, tmux_bin: str = "tmux", timeout: float = 45.0) -> bool:
    """Bring the stand-in session up if it is not already. True once its agent is running."""
    name = route["fallback_session"]
    match = route.get("fallback_match", "")
    if session_running(name, match, tmux_bin):
        return True
    cwd = os.path.expanduser(route.get("cwd") or str(Path.home()))
    command = route.get("fallback_command", "")
    if not command:
        _log(f"no fallback_command for '{name}'")
        return False
    if name not in {s["name"] for s in detect.tmux_sessions()}:
        subprocess.run([tmux_bin, "new-session", "-d", "-s", name, "-c", cwd],
                       capture_output=True, timeout=15)
        time.sleep(0.5)
    _log(f"starting stand-in agent in '{name}'")
    subprocess.run([tmux_bin, "send-keys", "-t", name, command, "Enter"],
                   capture_output=True, timeout=15)
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(2)
        if session_running(name, match, tmux_bin):
            return True
    _log(f"stand-in agent did not come up in '{name}' within {timeout:.0f}s")
    return False


def restart_unit(unit: str) -> bool:
    """Restart the bridge so it loads whichever config the link now names."""
    try:
        r = subprocess.run(["sudo", "-n", "systemctl", "restart", unit],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        _log(f"could not restart {unit}: {exc}")
        return False
    if r.returncode != 0:
        _log(f"could not restart {unit}: {(r.stderr or '').strip()[:160]}")
        return False
    return True


def apply(cfg: dict, verdicts: list[dict], tmux_bin: str = "tmux") -> list[str]:
    """Route each configured bot to the agent that can actually answer. Returns notices."""
    section = cfg.get("failover") or {}
    if not section.get("enabled", False):
        return []
    by_name = {v["name"]: v for v in verdicts}
    notices = []
    for route in section.get("routes", []):
        verdict = by_name.get(route.get("agent"))
        if verdict is None:
            continue                       # no reading this pass: never guess a route
        link = route["config_link"]
        here = current_target(link)
        primary, fallback = route["primary_config"], route["fallback_config"]
        if here not in (primary, fallback):
            _log(f"{link} points at '{here}', which is neither configured config — leaving it alone")
            continue
        want = fallback if verdict["degraded"] else primary
        if want == here:
            continue
        if want == fallback:
            if not ensure_session(route, tmux_bin):
                notices.append(f"⚠️ {route['agent']} nemůže pracovat a záskok se nepodařilo nastartovat. "
                               f"Nechávám původní trasu.")
                continue
            if not (point_at(link, fallback) and restart_unit(route["unit"])):
                notices.append(f"⚠️ {route['agent']} nemůže pracovat a přepnutí na záskok selhalo.")
                point_at(link, primary)
                continue
            reason = verdict.get("resets_at")
            notices.append(f"🔁 {route['agent']} nebere práci — přepnuto na záskok "
                           f"({route.get('fallback_label', 'Claude')}). Piš dál sem, odpovídá teď on."
                           + (f" Původní agent se obnoví: {reason}." if reason else ""))
        else:
            if not (point_at(link, primary) and restart_unit(route["unit"])):
                notices.append(f"⚠️ {route['agent']} je zpátky, ale přepnutí nazpět selhalo. "
                               f"Odpovídá pořád záskok.")
                continue
            notices.append(f"🔁 {route['agent']} je zpátky ve formě — přepnuto zpět na něj.")
        _log(f"{route['agent']}: {here} → {want}")
    return notices
