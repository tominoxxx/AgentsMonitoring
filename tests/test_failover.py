"""Routing a bot to a stand-in when its own agent cannot work.

Detecting a degraded agent and then doing nothing is half an answer — the messages still go
nowhere. These tests pin the parts that make the other half safe: never point a bot at a
session that is not ready, never flap, and never guess.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentsmon import failover


def verdict(name="Master", degraded=False, resets_at=None):
    return {"name": name, "degraded": degraded, "reason": "usage_limit" if degraded else None,
            "resets_at": resets_at, "model": None, "model_mismatch": False}


class FailoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        (d / "primary.json").write_text("{}")
        (d / "fallback.json").write_text("{}")
        self.link = d / "config.json"
        self.link.symlink_to("primary.json")
        self.route = {
            "agent": "Master", "config_link": str(self.link),
            "primary_config": "primary.json", "fallback_config": "fallback.json",
            "unit": "bridge", "fallback_session": "Stand-in",
            "fallback_command": "claude", "fallback_match": "claude",
        }
        self.cfg = {"failover": {"enabled": True, "routes": [self.route]}}

    def _apply(self, v, *, session_ok=True, restart_ok=True):
        with patch.object(failover, "ensure_session", return_value=session_ok) as sess, \
             patch.object(failover, "restart_unit", return_value=restart_ok) as restart:
            notices = failover.apply(self.cfg, [v])
        return notices, sess, restart

    def test_degraded_agent_hands_the_bot_to_the_standin(self):
        notices, _, restart = self._apply(verdict(degraded=True))
        self.assertEqual(failover.current_target(str(self.link)), "fallback.json")
        restart.assert_called_once_with("bridge")
        self.assertTrue(any("přepnuto na záskok" in n for n in notices))

    def test_recovery_hands_it_back(self):
        self._apply(verdict(degraded=True))
        notices, _, restart = self._apply(verdict(degraded=False))
        self.assertEqual(failover.current_target(str(self.link)), "primary.json")
        self.assertTrue(any("zpátky" in n for n in notices))

    def test_a_repeated_verdict_does_not_restart_anything(self):
        self._apply(verdict(degraded=True))
        notices, _, restart = self._apply(verdict(degraded=True))
        self.assertEqual(notices, [])
        restart.assert_not_called()

    def test_a_standin_that_will_not_start_leaves_the_route_alone(self):
        """A bridge attached to a missing session is a dead bot — worse than a degraded one."""
        notices, _, restart = self._apply(verdict(degraded=True), session_ok=False)
        self.assertEqual(failover.current_target(str(self.link)), "primary.json")
        restart.assert_not_called()
        self.assertTrue(any("nepodařilo" in n for n in notices))

    def test_a_failed_restart_is_rolled_back(self):
        notices, _, _ = self._apply(verdict(degraded=True), restart_ok=False)
        self.assertEqual(failover.current_target(str(self.link)), "primary.json")
        self.assertTrue(any("selhalo" in n for n in notices))

    def test_no_reading_means_no_decision(self):
        with patch.object(failover, "restart_unit") as restart:
            self.assertEqual(failover.apply(self.cfg, []), [])
            restart.assert_not_called()
        self.assertEqual(failover.current_target(str(self.link)), "primary.json")

    def test_an_unrecognised_link_target_is_never_overwritten(self):
        self.link.unlink()
        self.link.symlink_to("something-else.json")
        notices, _, restart = self._apply(verdict(degraded=True))
        self.assertEqual(failover.current_target(str(self.link)), "something-else.json")
        restart.assert_not_called()

    def test_disabled_by_default(self):
        self.assertEqual(failover.apply({}, [verdict(degraded=True)]), [])

    def test_the_cooldown_is_passed_on_to_the_user(self):
        notices, _, _ = self._apply(verdict(degraded=True, resets_at="Sep 15th, 7:05 AM"))
        self.assertTrue(any("Sep 15th" in n for n in notices))

    def test_pointing_is_atomic_and_leaves_no_debris(self):
        failover.point_at(str(self.link), "fallback.json")
        self.assertEqual(failover.current_target(str(self.link)), "fallback.json")
        self.assertFalse(self.link.with_name("config.json.switching").exists())


if __name__ == "__main__":
    unittest.main()
