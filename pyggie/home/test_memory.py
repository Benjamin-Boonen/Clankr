"""Tests for the semantic-memory refresh and the summarizer call (COMPRESSION_AUDIT.md 3-5)."""
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase

from . import context, ollama
from .models import Chat, Message


class FakeResponse:
    def __init__(self, data, ok=True, status=200, text=""):
        self._data, self.ok, self.status_code, self.text = data, ok, status, text

    def json(self):
        return self._data


def make_chat(n_pairs, size=1000):
    chat = Chat.objects.create(user=User.objects.create(username=f"u{User.objects.count()}"), title="t")
    for _ in range(n_pairs):
        Message.objects.create(chat=chat, role="user", content="q" * size)
        Message.objects.create(chat=chat, role="ai", content="a" * size)
    return chat


class RefreshMemoryTests(TestCase):
    def test_waits_until_enough_older_text_has_piled_up(self):
        chat = make_chat(4, size=100)
        summarize = mock.Mock(return_value="S" * 100)
        _, _, changed = context.refresh_chat_memory(chat, summarize, recent=2)
        self.assertFalse(changed)
        summarize.assert_not_called()

    def test_summarizes_in_small_batches_and_checkpoints_all_older_turns(self):
        chat = make_chat(20)                       # 40 msgs x 1000c
        sizes = []

        def summarize(previous, turns):
            sizes.append(sum(len(t["content"]) for t in turns))
            return "M" * 200
        summary, through_id, changed = context.refresh_chat_memory(chat, summarize, recent=4)
        self.assertTrue(changed)
        self.assertGreater(len(sizes), 1)
        self.assertTrue(all(s <= context.BATCH_CHARS for s in sizes))
        last_older = list(chat.messages.filter(role__in=("user", "ai")).order_by("id"))[-5].id
        self.assertEqual(through_id, last_older)
        self.assertEqual(context.load_chat_memory(chat)[1], through_id)

    def test_failure_midway_keeps_progress_already_saved(self):
        chat = make_chat(20)
        calls = []

        def summarize(previous, turns):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("boom")
            return "M" * 200
        summary, through_id, changed = context.refresh_chat_memory(chat, summarize, recent=4)
        self.assertTrue(changed)
        self.assertGreater(through_id, 0)
        self.assertEqual(context.load_chat_memory(chat)[1], through_id)

    def test_first_batch_failure_propagates_and_saves_nothing(self):
        chat = make_chat(20)
        with self.assertRaises(RuntimeError):
            context.refresh_chat_memory(chat, mock.Mock(side_effect=RuntimeError("boom")), recent=4)
        self.assertEqual(context.load_chat_memory(chat)[1], 0)


class SummarizeHistoryTests(TestCase):
    def setUp(self):
        ollama._ctx_overrides.pop("m", None)

    def test_sends_num_ctx_when_prompt_exceeds_default(self):
        seen = {}

        def post(url, json=None, **kw):
            seen.update(json["options"])
            return FakeResponse({"message": {"content": "ok " * 20}, "done_reason": "stop"})
        turns = [{"role": "user", "content": "x" * 1000}] * 8
        with mock.patch.object(ollama.requests, "post", post):
            ollama.summarize_history("m", "P" * 9000, turns)
        self.assertGreater(seen.get("num_ctx", 0), 4096)
        self.assertEqual(seen["num_ctx"] % ollama.NUM_CTX_STEP, 0)

    def test_small_prompt_leaves_num_ctx_alone(self):
        seen = {}

        def post(url, json=None, **kw):
            seen.update(json["options"])
            return FakeResponse({"message": {"content": "ok " * 20}, "done_reason": "stop"})
        with mock.patch.object(ollama.requests, "post", post):
            ollama.summarize_history("m", "short", [{"role": "user", "content": "hi"}])
        self.assertNotIn("num_ctx", seen)

    def test_truncated_reply_is_retried_shorter(self):
        replies = iter([FakeResponse({"message": {"content": "cut off mid sen"}, "done_reason": "length"}),
                        FakeResponse({"message": {"content": "complete memory " * 5}, "done_reason": "stop"})])
        prompts = []

        def post(url, json=None, **kw):
            prompts.append(json["messages"][0]["content"])
            return next(replies)
        with mock.patch.object(ollama.requests, "post", post):
            out = ollama.summarize_history("m", "", [{"role": "user", "content": "hi"}])
        self.assertEqual(out, ("complete memory " * 5).strip())
        self.assertIn("under 900 words", prompts[0])
        self.assertIn("under 450 words", prompts[1])

    def test_still_truncated_is_trimmed_to_last_complete_line(self):
        reply = FakeResponse({"message": {"content": "- first fact\n- second fact\n- third fa"},
                              "done_reason": "length"})
        with mock.patch.object(ollama.requests, "post", lambda *a, **k: reply):
            out = ollama.summarize_history("m", "", [{"role": "user", "content": "hi"}])
        self.assertEqual(out, "- first fact\n- second fact")
