"""A restart command must not carry a pinned session id.

The Master agent's restart was `codex … resume 01a07392-…`. That works until the rollout
is gone, and then every pass "restarts" the agent into a broken resume — successfully,
as far as a liveness check can tell, because the process does come up.
"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentsmon import keepalive


AGENT = {
    "name": "Alfred - Master",
    "restart": "codex --dangerously-bypass-approvals-and-sandbox resume {codex_session}",
    "restart_fallback": "codex --dangerously-bypass-approvals-and-sandbox",
    "cwd": "/home/alfred",
}


class RestartResolutionTests(unittest.TestCase):
    def test_placeholder_resolves_to_the_current_rollout(self):
        with patch.object(keepalive.detect, "_codex_session_for_cwd", return_value="abc-123"):
            self.assertEqual(keepalive._resolve_restart(AGENT, "/home/alfred"),
                             "codex --dangerously-bypass-approvals-and-sandbox resume abc-123")

    def test_missing_rollout_starts_fresh_instead_of_resuming_nothing(self):
        with patch.object(keepalive.detect, "_codex_session_for_cwd", return_value=None):
            self.assertEqual(keepalive._resolve_restart(AGENT, "/home/alfred"),
                             "codex --dangerously-bypass-approvals-and-sandbox")

    def test_a_broken_resolver_never_produces_a_half_expanded_command(self):
        with patch.object(keepalive.detect, "_codex_session_for_cwd", side_effect=OSError):
            out = keepalive._resolve_restart(AGENT, "/home/alfred")
        self.assertNotIn("{codex_session}", out)

    def test_without_a_fallback_nothing_is_launched_rather_than_something_broken(self):
        agent = {k: v for k, v in AGENT.items() if k != "restart_fallback"}
        with patch.object(keepalive.detect, "_codex_session_for_cwd", return_value=None):
            self.assertEqual(keepalive._resolve_restart(agent, "/home/alfred"), "")

    def test_plain_commands_are_untouched(self):
        agent = {"name": "Claude", "restart": "claude --continue --dangerously-skip-permissions"}
        self.assertEqual(keepalive._resolve_restart(agent, "/home/alfred"), agent["restart"])


if __name__ == "__main__":
    unittest.main()
