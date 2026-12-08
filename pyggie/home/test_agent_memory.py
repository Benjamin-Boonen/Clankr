"""Regression tests for incremental semantic memory in Agent Mode."""
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase

from . import agent, context


class AgentTranscriptMemoryTests(SimpleTestCase):
    def setUp(self):
        self.recent = mock.patch.object(agent, "RECENT_MESSAGES", 1)
        self.recent.start()
        self.addCleanup(self.recent.stop)

    def _run(self, transcript):
        return SimpleNamespace(msgs=[dict(message) for message in transcript])

    def test_old_agent_history_is_summarized_and_recent_tail_is_retained(self):
        transcript = [
            {"role": "user", "content": "Original objective: " + "A" * 100},
            {"role": "assistant", "content": "Old analysis " + "B" * 100},
            {"role": "tool", "tool_name": "read_file", "content": "Important finding " + "C" * 100},
            {"role": "assistant", "content": "Recent conclusion"},
            {"role": "user", "content": "Continue from here"},
        ]
        run = self._run(transcript)
        with mock.patch.object(context, "REFRESH_MIN_CHARS", 1), \
             mock.patch.object(context, "BATCH_CHARS", 8000), \
             mock.patch.object(agent.ollama, "summarize_history", return_value="S" * 80) as summarize:
            summary, count, changed = agent._refresh_agent_memory(run, transcript, "test-model")

        self.assertTrue(changed)
        self.assertEqual(count, 4)
        self.assertEqual(summary, "S" * 80)
        summarize.assert_called_once()
        prompt = agent._agent_prompt_transcript(transcript, summary, count)
        self.assertEqual(prompt[-1], transcript[-1])
        self.assertEqual(prompt[-2], transcript[-2])
        self.assertEqual(prompt[-3]["role"], "system")
        self.assertTrue(prompt[-3]["content"].startswith(context.MEMORY_MARKER))
        # The persisted run transcript remains complete and untouched.
        self.assertEqual([m for m in run.msgs if not m.get(agent.STATE_MARKER)], transcript)

    def test_tool_call_and_result_are_never_split_between_summary_batches(self):
        transcript = [
            {"role": "user", "content": "U" * 100},
            {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "read_file", "arguments": {"path": "notes.txt"}}}]},
            {"role": "tool", "tool_name": "read_file", "content": "R" * 200},
            {"role": "assistant", "content": "A" * 200},
            {"role": "user", "content": "Recent request"},
        ]
        run = self._run(transcript)
        batches = []

        def summarize(previous, turns):
            batches.append(turns)
            return "M" * 80

        with mock.patch.object(context, "REFRESH_MIN_CHARS", 1), \
             mock.patch.object(context, "BATCH_CHARS", 100), \
             mock.patch.object(agent.ollama, "summarize_history", side_effect=summarize):
            _, count, changed = agent._refresh_agent_memory(run, transcript, "test-model")

        self.assertTrue(changed)
        self.assertEqual(count, 4)
        tool_batch = next(batch for batch in batches
                          if any(turn["role"] == "tool" for turn in batch))
        self.assertEqual([turn["role"] for turn in tool_batch], ["assistant", "tool"])

    def test_failed_summary_does_not_advance_checkpoint(self):
        transcript = [
            {"role": "user", "content": "U" * 200},
            {"role": "assistant", "content": "A" * 200},
            {"role": "assistant", "content": "Recent"},
            {"role": "user", "content": "Latest"},
        ]
        run = self._run(transcript)
        with mock.patch.object(context, "REFRESH_MIN_CHARS", 1), \
             mock.patch.object(agent.ollama, "summarize_history", side_effect=RuntimeError("offline")):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                agent._refresh_agent_memory(run, transcript, "test-model")

        state = agent._working_state(run)
        self.assertEqual(state.get("transcript_summary", ""), "")
        self.assertEqual(state.get("summarized_count", 0), 0)

    def test_no_summarizer_call_until_old_history_passes_threshold(self):
        transcript = [
            {"role": "user", "content": "short"},
            {"role": "assistant", "content": "also short"},
            {"role": "user", "content": "recent"},
        ]
        run = self._run(transcript)
        with mock.patch.object(context, "REFRESH_MIN_CHARS", 1000), \
             mock.patch.object(agent.ollama, "summarize_history") as summarize:
            summary, count, changed = agent._refresh_agent_memory(run, transcript, "test-model")

        self.assertEqual(summary, "")
        self.assertEqual(count, 0)
        self.assertFalse(changed)
        summarize.assert_not_called()
