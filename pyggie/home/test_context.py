"""Tests for shared prompt-history budgeting."""
from django.test import SimpleTestCase

from .context import compact_messages, context_pressure, estimate_tokens


class ContextBudgetTests(SimpleTestCase):
    def test_short_history_is_returned_unchanged(self):
        messages = [{"role": "user", "content": "hello"}]
        compacted = compact_messages(messages)
        self.assertEqual(compacted, messages)
        self.assertIsNot(compacted, messages)  # prompt copies never alias the transcript

    def test_compaction_preserves_original_and_recent_tail(self):
        messages = [
            {"role": "user", "content": "Original objective: preserve this " + "A" * 8000},
            {"role": "assistant", "content": "old answer " + "B" * 5000},
            {"role": "tool", "tool_name": "web_search", "content": "evidence " + "C" * 5000},
        ] + [{"role": "user", "content": f"recent-{i}"} for i in range(8)]
        original = [dict(message) for message in messages]
        compacted = compact_messages(messages, budget_chars=10000, recent=8)

        # Compaction only affects the prompt copy; the persisted transcript stays intact.
        self.assertEqual(messages, original)
        self.assertTrue(compacted[0]["content"].startswith("Original objective: preserve this"))
        self.assertIn("message excerpted", compacted[0]["content"])
        self.assertEqual(compacted[-1], messages[-1])
        self.assertEqual(compacted[-2], messages[-2])
        self.assertEqual(compacted[2]["role"], "tool")
        self.assertEqual(compacted[2]["tool_name"], "web_search")
        self.assertIn("excerpted", compacted[1]["content"])

    def test_context_pressure_recommends_handoff_only_when_very_long(self):
        short = [{"role": "user", "content": "small"}]
        self.assertFalse(context_pressure(short, budget_chars=1000)["suggest_new_chat"])
        long = [{"role": "user", "content": "x" * 2000}]
        report = context_pressure(long, budget_chars=1000)
        self.assertTrue(report["suggest_new_chat"])
        self.assertEqual(report["level"], "critical")
        self.assertGreater(report["estimated_tokens"], 1)

    def test_estimate_tokens_is_approximate_and_nonzero(self):
        self.assertGreaterEqual(estimate_tokens([]), 1)
        self.assertGreater(estimate_tokens([{"role": "user", "content": "x" * 100}]), 1)


class CompactionRegressionTests(SimpleTestCase):
    """COMPRESSION_AUDIT.md findings 1 and 2."""

    def test_memory_checkpoint_is_never_clipped(self):
        from .context import memory_message
        memory = memory_message("S" * 6000)
        recent = [{"role": "user" if i % 2 == 0 else "assistant", "content": "x" * 5000} for i in range(10)]
        out = compact_messages([memory] + recent)
        self.assertEqual(out[0]["content"], memory["content"])
        self.assertLessEqual(estimate_tokens(out), 10000)

    def test_agent_transcript_with_big_tool_args_fits_and_stays_paired(self):
        import copy
        transcript = [{"role": "user", "content": "Solve the task"}]
        for _ in range(60):
            transcript.append({"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "run_script", "arguments": {"code": "print(1)\n" * 300}}}]})
            transcript.append({"role": "tool", "tool_name": "run_script", "content": "o" * 4000})
        original = copy.deepcopy(transcript)
        out = compact_messages(transcript)
        self.assertEqual(transcript, original)                    # non-mutating, incl. tool_calls
        self.assertLessEqual(estimate_tokens(out), 10000)
        self.assertEqual(out[0]["content"], "Solve the task")     # objective kept
        for i, message in enumerate(out):                         # no orphaned tool results
            if message["role"] == "tool":
                self.assertIn(out[i - 1]["role"], ("assistant", "tool"))

    def test_json_string_tool_arguments_are_clipped_and_stay_valid_json(self):
        import json as _json
        big = _json.dumps({"code": "z" * 5000})
        messages = [{"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "run_script", "arguments": big}}]}] + \
                   [{"role": "user", "content": "y" * 3000} for _ in range(12)]
        out = compact_messages(messages, budget_tokens=3000)
        args = out[0]["tool_calls"][0]["function"]["arguments"] if out[0].get("tool_calls") else None
        if args is not None:
            self.assertLess(len(_json.loads(args)["code"]), 5000)
