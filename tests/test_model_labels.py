"""Model labels read the same way whatever the maker (reported 2026-09-04).

Claude ids were already rendered as "Fable 5.1", but OpenAI ids came out as the whole id
upper-cased: "GPT-6-ASTRA" next to "Fable 5.1" looked like two different dashboards.
The label must come out identical whether it was read from the rollout, from argv, or
from a daemon's config — that is why every path is exercised here.
"""
import os, re, sys, tempfile, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentsmon import detect


class OpenAIModelLabels(unittest.TestCase):
    def test_codename_after_the_version_is_a_word(self):
        self.assertEqual(detect._pretty_model("gpt-6-astra"), "GPT-6 Astra")
        self.assertEqual(detect._pretty_model("openai/gpt-5.6-sol"), "GPT-5.6 Sol")
        self.assertEqual(detect._pretty_model("gpt-5.6-sol-mini"), "GPT-5.6 Sol Mini")

    def test_plain_versions_keep_the_dash(self):
        self.assertEqual(detect._pretty_model("gpt-5.5"), "GPT-5.5")
        self.assertEqual(detect._pretty_model("gpt-4o"), "GPT-4o")
        self.assertEqual(detect._pretty_model("o3-mini"), "O3 Mini")

    def test_non_openai_ids_are_left_alone(self):
        self.assertEqual(detect._pretty_model("SomeLocalThing"), "SomeLocalThing")

    def test_argv_path_matches_rollout_path(self):
        """`--model gpt-6-astra` on the command line and `"model":"gpt-6-astra"` in the
        rollout head must render the same label — the dashboard flips between the two
        sources during the first minute of a session."""
        argv = detect._model_from_argv(["codex resume 0123 --model gpt-6-astra -c x=y"])
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8") as fh:
            fh.write('{"type":"session_meta","payload":{"cwd":"/home/x"}}\n')
            fh.write('{"type":"turn_context","payload":{"model":"gpt-6-astra","model_provider":"openai"}}\n')
            path = fh.name
        try:
            rollout = detect._rollout_model(path)
        finally:
            os.unlink(path)
        self.assertEqual(argv, "GPT-6 Astra")
        self.assertEqual(rollout, "GPT-6 Astra")

    def test_runtime_model_switch_wins_over_the_launch_model(self):
        """A long-lived Codex session switched with /model must report what it runs NOW.

        The reader took the head of the rollout, i.e. the model the session was launched
        with. On 2026-09-16 the Master session had been on gpt-5.6-terra for a day while
        its 54 MB rollout still opened with gpt-6-astra, and that stale id is what the
        dashboard displayed.
        """
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8") as fh:
            fh.write('{"type":"session_meta","payload":{"cwd":"/home/x"}}\n')
            fh.write('{"type":"turn_context","payload":{"model":"gpt-6-astra"}}\n')
            fh.write('{"type":"response_item","payload":{"text":"a long conversation"}}\n' * 200)
            fh.write('{"type":"turn_context","payload":{"model":"gpt-5.6-terra"}}\n')
            path = fh.name
        try:
            self.assertEqual(detect._rollout_model(path), "GPT-5.6 Terra")
        finally:
            os.unlink(path)

    def test_a_model_shaped_value_is_required(self):
        """Not every "model" key in a rollout is a model id — tool output carries JSON too."""
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8") as fh:
            fh.write('{"type":"turn_context","payload":{"model":"gpt-6-astra"}}\n')
            fh.write('{"type":"response_item","payload":{"model":"the model we discussed at length"}}\n')
            path = fh.name
        try:
            self.assertEqual(detect._rollout_model(path), "GPT-6 Astra")
        finally:
            os.unlink(path)

    def test_builtin_kind_beats_a_config_keyword_found_earlier(self):
        """Built-in classification is first across the whole tree, not within each command.

        Master's tree lists `…/bin/codex-code-mode-host` before the real `codex` process.
        The built-in pattern rightly skips the helper; a config match on the bare substring
        "codex" then claimed the session, and with the wrong kind the model was never
        resolved at all.
        """
        cmds = ["/home/u/.codex/packages/standalone/releases/0.153.4/bin/codex-code-mode-host",
                "codex --dangerously-bypass-approvals-and-sandbox"]
        extra = [("Alfred - Master", "Codex Master", re.compile(re.escape("codex")))]
        kind, label, _ = detect._classify(cmds, extra)
        self.assertEqual(kind, "codex")
        self.assertEqual(label, "Codex")

    def test_config_match_still_wins_for_an_unknown_agent(self):
        cmds = ["/usr/bin/python3 -m myagent serve"]
        extra = [("My Agent", "My Agent", re.compile(re.escape("myagent")))]
        kind, label, _ = detect._classify(cmds, extra)
        self.assertEqual((kind, label), ("My Agent", "My Agent"))

    def test_claude_and_gemini_routes_unchanged(self):
        self.assertEqual(detect.prettify_model("claude-fable-5-1"), "Fable 5.1")
        self.assertEqual(detect.prettify_model("gemini-3-flash"), "Gemini 3 Flash")

    def test_pretty_label_still_colours_as_openai(self):
        self.assertEqual(detect.vendor_for_model("GPT-6 Astra"), "openai")
        self.assertEqual(detect.vendor_for_model("GPT-5.6 Sol"), "openai")


if __name__ == "__main__":
    unittest.main()
