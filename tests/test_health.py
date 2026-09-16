"""Health detection: alive is not the same as able to work.

These tests encode the 2026-09-10 outage — five days of a live Master session refusing
every turn while the dashboard stayed green — and the false positives that would make the
signal useless if it cried wolf.
"""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from agentsmon import health, notify


REAL_BANNER = """
› [TG] proč nereagujes? [bridge receipt: user:517297048]


■ You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to purchase more
credits or try again at Sep 15th, 2026 7:05 AM.


› Ask Codex to do anything
"""

WORKING_PANE = """
• Ran journalctl -u miles-dashboard --no-pager -n 80
  └ Hint: You are currently not seeing messages from other users.

• Mám potvrzené chyby: GHL má špatnou doménu; XDent používá jinou autentizační hlavičku.

› Ask Codex to do anything
"""


class ScanTests(unittest.TestCase):
    def test_real_usage_limit_banner_is_detected(self):
        hit = health.scan(REAL_BANNER)
        self.assertIsNotNone(hit)
        reason, evidence = hit
        self.assertEqual(reason, "usage_limit")
        self.assertIn("usage limit", evidence.lower())

    def test_cooldown_is_extracted_for_the_human(self):
        self.assertIn("Sep 15th", health.resets_at(REAL_BANNER) or "")

    def test_working_pane_is_clean(self):
        self.assertIsNone(health.scan(WORKING_PANE))

    def test_empty_or_unreadable_pane_is_never_degraded(self):
        # An unreadable pane is absence of evidence, not evidence of failure.
        self.assertIsNone(health.scan(""))
        self.assertIsNone(health.scan("   \n\n  "))

    def test_conversation_about_limits_does_not_trip_the_detector(self):
        # The user and the agent discuss rate limits constantly; only a provider refusal counts.
        for benign in [
            "› [TG] co se stane až narazíme na usage limit?",
            "• Přidal jsem retry na rate limit do klienta.",
            "  # NOTE: quota handling lives in runtime_bridge.py",
            "• Ran grep -rn 'rate limit' agent2telegram/",
        ]:
            with self.subTest(benign=benign):
                self.assertIsNone(health.scan(benign))

    def test_most_recent_state_wins(self):
        # Hit the limit, then recovered: the scrollback holds both and only the latest is true.
        recovered = REAL_BANNER + "\n• Pokračuji v práci na dashboardu.\n› Ask Codex to do anything\n"
        self.assertIsNone(health.scan(recovered.replace("You've hit your usage limit", "(dříve limit)")))
        # ...and while it is still the newest line, it is still reported.
        self.assertIsNotNone(health.scan(REAL_BANNER))


class CheckTests(unittest.TestCase):
    def _check(self, agent, pane, label=None):
        with patch.object(health, "pane_text", return_value=pane):
            return health.check(agent, label=label)

    def test_degraded_verdict_carries_evidence_and_cooldown(self):
        v = self._check({"name": "Alfred - Master"}, REAL_BANNER)
        self.assertTrue(v["degraded"])
        self.assertEqual(v["reason"], "usage_limit")
        self.assertIn("Sep 15th", v["resets_at"])

    def test_healthy_agent_reports_nothing(self):
        v = self._check({"name": "Alfred - Master"}, WORKING_PANE)
        self.assertFalse(v["degraded"])
        self.assertIsNone(v["reason"])

    def test_expected_model_mismatch_is_flagged(self):
        v = self._check({"name": "m", "expected_model": "GPT-6 Astra"}, WORKING_PANE, label="GPT-5.6 Terra")
        self.assertTrue(v["model_mismatch"])

    def test_matching_model_is_not_flagged(self):
        v = self._check({"name": "m", "expected_model": "GPT-6 Astra"}, WORKING_PANE, label="gpt-6 astra")
        self.assertFalse(v["model_mismatch"])

    def test_no_expectation_means_no_opinion(self):
        v = self._check({"name": "m"}, WORKING_PANE, label="whatever")
        self.assertFalse(v["model_mismatch"])


class TransitionTests(unittest.TestCase):
    def test_degradation_announces_once_not_every_pass(self):
        v = {"name": "m", "degraded": True, "reason": "usage_limit", "model": None, "model_mismatch": False}
        first = health.transitions({}, [v])
        self.assertEqual([k for k, _ in first], ["degraded"])
        again = health.transitions({"m": v}, [v])
        self.assertEqual(again, [])

    def test_recovery_is_announced_too(self):
        was = {"m": {"name": "m", "degraded": True, "reason": "usage_limit", "model": None}}
        now = {"name": "m", "degraded": False, "reason": None, "model": None, "model_mismatch": False}
        self.assertEqual([k for k, _ in health.transitions(was, [now])], ["recovered"])

    def test_a_different_reason_is_a_new_event(self):
        was = {"m": {"name": "m", "degraded": True, "reason": "usage_limit", "model": None}}
        now = {"name": "m", "degraded": True, "reason": "auth", "model": None, "model_mismatch": False}
        self.assertEqual([k for k, _ in health.transitions(was, [now])], ["degraded"])

    def test_describe_is_plain_text_a_human_can_act_on(self):
        text = health.describe("degraded", {"name": "Master", "reason": "usage_limit",
                                            "resets_at": "Sep 15th, 2026 7:05 AM",
                                            "evidence": "■ You've hit your usage limit."})
        self.assertIn("Master", text)
        self.assertIn("Sep 15th", text)


class NotifyTests(unittest.TestCase):
    def test_disabled_by_default(self):
        self.assertFalse(notify.send({}, "text"))

    def test_token_and_chat_are_read_from_the_bridge_config(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "config.json")
            with open(path, "w") as f:
                json.dump({"token": "123:ABC", "allowed_user_ids": [42]}, f)
            spec = {"enabled": True, "token_file": path}
            self.assertEqual(notify._read_token(spec), "123:ABC")
            self.assertEqual(notify._read_chat_id(spec), 42)

    def test_a_failed_send_is_dropped_not_retried(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "config.json")
            with open(path, "w") as f:
                json.dump({"token": "123:ABC", "allowed_user_ids": [42]}, f)
            cfg = {"notify": {"telegram": {"enabled": True, "token_file": path}}}
            with patch.object(notify.urllib.request, "urlopen", side_effect=OSError("down")) as opened:
                self.assertFalse(notify.send(cfg, "text"))
            self.assertEqual(opened.call_count, 1)


if __name__ == "__main__":
    unittest.main()
