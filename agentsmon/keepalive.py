"""Keepalive supervisor — restart anything that died.

For each configured agent we check two things: does its tmux **session** exist, and is its
**agent process** actually alive inside it (a session can survive while the agent crashed to a
bare shell). If the session is gone we recreate it and launch the agent; if the agent died in a
surviving session we re-send the launch command. Daemons with a ``restart`` command are
relaunched when down. A directory lock prevents overlapping runs (it's safe to call every minute
from cron/systemd/launchd).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from . import config, detect, failover, health, notify


def _attempts_path() -> Path:
    return config.state_dir() / "keepalive_attempts.json"


def _load_attempts() -> dict:
    try:
        return json.loads(_attempts_path().read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def _save_attempts(attempts: dict) -> None:
    try:
        _attempts_path().write_text(json.dumps(attempts), encoding="utf-8")
    except OSError:
        pass


def _log(msg: str) -> None:
    line = f"{time.strftime('%F %T')} {msg}"
    print(line, flush=True)
    try:
        (config.state_dir() / "keepalive.log").open("a", encoding="utf-8").write(line + "\n")
    except OSError:
        pass


def heartbeat_path() -> Path:
    return config.state_dir() / "keepalive_heartbeat"


def _heartbeat() -> None:
    """Stamp the time of the last completed pass. A supervisor that silently stops running is
    the worst failure mode (dead agents stay dead and nothing says so); a fresh stamp is the
    only proof it is alive — a local module can watch it, the dashboard shows nothing otherwise."""
    try:
        heartbeat_path().write_text(str(int(time.time())), encoding="utf-8")
    except OSError:
        pass


def _acquire_lock(stale: int = 300) -> bool:
    """Directory lock; steal it if older than *stale* seconds (a crashed previous run)."""
    lock = config.state_dir() / "keepalive.lock"
    try:
        lock.mkdir()
        return True
    except FileExistsError:
        try:
            if time.time() - lock.stat().st_mtime > stale:
                lock.rmdir()
                lock.mkdir()
                return True
        except OSError:
            pass
        return False


def _release_lock() -> None:
    try:
        (config.state_dir() / "keepalive.lock").rmdir()
    except OSError:
        pass


def _alive(name: str, match_kw: str, sessions: dict, children: dict, procs: dict) -> tuple[bool, bool]:
    """Return (session_exists, agent_alive)."""
    if name not in sessions:
        return False, False
    tree = detect._subtree(detect._pane_pids(name), children)
    if not match_kw:
        return True, True
    return True, any(match_kw in procs.get(p, "") for p in tree)


def _resolve_restart(agent: dict, cwd: str) -> str:
    """Expand ``{codex_session}`` in a restart command to the session that actually exists now.

    Pinning a rollout id into the config is a trap with a long fuse: the command keeps
    working until that rollout is gone, and then keepalive "restarts" the agent into a
    broken resume forever. Because the process does come up, a liveness-only supervisor
    reports success every single pass — this is the same blind spot agentsmon.health
    exists to close, so it must not be re-opened by the config.

    When nothing can be resolved, ``restart_fallback`` (a command that starts fresh
    rather than resuming) is used instead of guessing.
    """
    cmd = agent.get("restart", "")
    if "{codex_session}" not in cmd:
        return cmd
    sid = None
    try:
        sid = detect._codex_session_for_cwd(cwd)
    except Exception:
        sid = None
    if sid:
        return cmd.replace("{codex_session}", sid)
    fallback = agent.get("restart_fallback", "")
    _log(f"agent '{agent.get('name')}': no Codex rollout for {cwd} → "
         f"{'starting fresh' if fallback else 'no usable restart command'}")
    return fallback


def _start(agent: dict, tmux_bin: str, recreate: bool = False) -> None:
    name = agent["name"]
    cwd = os.path.expanduser(agent.get("cwd") or str(Path.home()))
    cmd = _resolve_restart(agent, cwd)
    if recreate:
        # The session survives but the agent won't relaunch into it (the pane is stuck in a
        # half-dead state). Kill it so it's recreated clean instead of send-keys'ing into the mess.
        subprocess.run([tmux_bin, "kill-session", "-t", name], capture_output=True, timeout=10)
        time.sleep(0.5)
    if name not in {s["name"] for s in detect.tmux_sessions()}:
        subprocess.run([tmux_bin, "new-session", "-d", "-s", name, "-c", cwd],
                       capture_output=True, timeout=10)
    if cmd:
        # Small settle so the shell is ready to receive the command.
        time.sleep(0.5)
        subprocess.run([tmux_bin, "send-keys", "-t", name, cmd, "Enter"],
                       capture_output=True, timeout=10)


def tick(cfg: dict) -> int:
    """One supervision pass. Returns the number of restarts performed."""
    tmux_bin = shutil.which(cfg.get("tmux_bin", "tmux")) or "tmux"
    sessions = {s["name"]: s for s in detect.tmux_sessions()}
    procs, children = detect._proc_table()
    restarts = 0
    attempts = _load_attempts()
    # A live agent still has to be able to take work; see agentsmon.health for why liveness
    # alone is the wrong question. Labels come from the same discovery the dashboard uses, so
    # an expected-model check compares against exactly what the UI shows.
    watch_health = cfg.get("health", {}).get("enabled", True)
    labels: dict = {}
    if watch_health:
        try:
            labels = {a["name"]: a.get("label") for a in detect.discover_agents(config.agent_matches(cfg))}
        except Exception:                     # discovery must never block supervision
            labels = {}
    verdicts: list[dict] = []
    for a in cfg.get("agents", []):
        if not a.get("enabled", True):
            continue
        name = a["name"]
        exists, alive = _alive(name, a.get("match", ""), sessions, children, procs)
        if alive:
            attempts.pop(name, None)          # recovered → clear the failure counter
            if watch_health:
                verdicts.append(health.check(a, tmux_bin, label=labels.get(name)))
            continue
        n = attempts.get(name, 0) + 1
        attempts[name] = n
        # First failure → plain restart (send-keys into the session). If it's STILL dead next pass,
        # the pane is stuck (a half-dead agent + a bare shell), so kill + recreate the session for a
        # clean launch instead of send-keys'ing into the mess forever.
        recreate = exists and n >= 2
        _log(f"agent '{name}' {'dead in session' if exists else 'session missing'} → "
             f"{'recreating session' if recreate else 'restarting'} (attempt {n})")
        _start(a, tmux_bin, recreate=recreate)
        restarts += 1
    for d in detect.daemon_status(cfg.get("daemons", [])):
        spec = next((x for x in cfg.get("daemons", []) if x.get("name") == d["name"]), {})
        if not spec.get("enabled", True):
            continue                       # explicitly stopped from the dashboard — don't revive it
        key = 'daemon:' + d['name']
        if d['up']:
            attempts.pop(key,None)
            continue
        attempts[key] = attempts.get(key,0) + 1
        threshold = max(1,int(spec.get('failure_threshold',3)))
        # Consecutive failed observations; exponential number of passes between retries.
        count = attempts[key]
        retry_due = count >= threshold and (count // threshold) & ((count // threshold)-1) == 0 and count % threshold == 0
        if retry_due and spec.get("restart"):
            _log(f"daemon '{d['name']}' down → restart")
            subprocess.run(spec["restart"], shell=True, capture_output=True, timeout=30)
            restarts += 1
    _save_attempts(attempts)
    if watch_health:
        _report_health(cfg, verdicts)
        # Routing runs off the same verdicts, after they have been reported: the user should
        # learn WHY the bot changed hands before being told that it did.
        try:
            for notice in failover.apply(cfg, verdicts, tmux_bin):
                _log(notice.replace("\n", " | "))
                notify.send(cfg, notice)
        except Exception as exc:          # routing must never break supervision
            _log(f"failover pass failed: {type(exc).__name__}: {exc}")
    return restarts


def _report_health(cfg: dict, verdicts: list[dict]) -> None:
    """Log and announce health *edges* only, then persist the current verdicts.

    A degraded agent is deliberately not restarted. Bouncing a session that is refusing work
    because of a provider quota loses its context and fixes nothing — the supervisor's job
    here is to say so, not to act.
    """
    previous = health.load_state()
    for kind, verdict in health.transitions(previous, verdicts):
        line = health.describe(kind, verdict)
        _log(line.replace("\n", " | "))
        notify.send(cfg, line)
    health.save_state({v["name"]: v for v in verdicts})


def run(loop: bool = False) -> int:
    cfg = config.load()
    if not cfg.get("keepalive", {}).get("enabled", True):
        return 0                       # keepalive disabled — restarts left to the user/another supervisor
    interval = cfg.get("keepalive", {}).get("interval_seconds", 60)
    while True:
        if _acquire_lock():
            try:
                n = tick(cfg)
                if n:
                    _log(f"pass complete: {n} restart(s)")
                _heartbeat()
            finally:
                _release_lock()
        else:
            _log("another keepalive run holds the lock — skipping")
        if not loop:
            return 0
        time.sleep(interval)
