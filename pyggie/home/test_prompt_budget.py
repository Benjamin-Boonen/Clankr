"""Regression tests for model-aware prompt budgeting."""
import json
from unittest import mock

from django.test import SimpleTestCase

from . import context, ollama


class HistoryBudgetTests(SimpleTestCase):
    def test_system_tools_output_and_safety_are_reserved_before_history(self):
        system = [{"role": "system", "content": "system instructions " * 20}]
        tools = [{"type": "function", "function": {"name": "lookup",
                 "description": "Look up a value", "parameters": {"type": "object"}}}]
        context_window = 8192
        output = 1024
        safety = 256
        system_tokens = context.estimate_tokens(system)
        tool_tokens = context.estimate_tokens([{
            "role": "system",
            "content": json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
        }])
        plan = context.calculate_history_budget(
            context_window, system, tools, output_tokens=output,
            safety_tokens=safety, history_limit=10000)
        self.assertEqual(plan["system_tokens"], system_tokens)
        self.assertEqual(plan["tool_tokens"], tool_tokens)
        self.assertEqual(plan["history_budget_tokens"],
                         min(10000, context_window - system_tokens - tool_tokens - output - safety))

    def test_history_limit_remains_an_upper_bound(self):
        plan = context.calculate_history_budget(
            32768, [{"role": "system", "content": "short"}],
            output_tokens=1024, safety_tokens=128, history_limit=2000)
        self.assertEqual(plan["history_budget_tokens"], 2000)

    def test_tiny_context_still_returns_a_positive_budget(self):
        plan = context.calculate_history_budget(
            512, [{"role": "system", "content": "large " * 500}],
            output_tokens=4096, safety_tokens=512)
        self.assertEqual(plan["history_budget_tokens"], 1)


class ModelContextPlannerTests(SimpleTestCase):
    def setUp(self):
        self.overrides = mock.patch.dict(ollama._ctx_overrides, {}, clear=True)
        self.overrides.start()
        self.addCleanup(self.overrides.stop)
        self.max_context = mock.patch.dict(ollama._max_ctx_cache, {}, clear=True)
        self.max_context.start()
        self.addCleanup(self.max_context.stop)

    def test_planner_grows_context_to_fit_history_and_output_reserve(self):
        with mock.patch.object(ollama, "get_max_ctx", return_value=16384), \
             mock.patch.object(ollama, "DEFAULT_NUM_CTX", 4096), \
             mock.patch.object(ollama, "MAX_NUM_CTX", 32768), \
             mock.patch.object(ollama, "NUM_CTX_STEP", 4096), \
             mock.patch.object(ollama, "CONTEXT_SAFETY_TOKENS", 256):
            ollama._max_ctx_cache["test-model"] = 16384
            history = [{"role": "user", "content": "important context " * 1200}]
            plan = ollama.plan_prompt_context(
                "test-model", [{"role": "system", "content": "instructions"}],
                history, num_predict=1024)
        self.assertGreater(plan["num_ctx"], 4096)
        self.assertLessEqual(plan["num_ctx"], 16384)
        self.assertGreater(plan["history_budget_tokens"], 1)
        self.assertEqual(ollama._ctx_overrides["test-model"], plan["num_ctx"])

    def test_model_limit_caps_context_and_history_budget(self):
        with mock.patch.object(ollama, "get_max_ctx", return_value=4096), \
             mock.patch.object(ollama, "DEFAULT_NUM_CTX", 4096), \
             mock.patch.object(ollama, "MAX_NUM_CTX", 32768), \
             mock.patch.object(ollama, "NUM_CTX_STEP", 4096), \
             mock.patch.object(ollama, "CONTEXT_SAFETY_TOKENS", 512):
            ollama._max_ctx_cache["small-model"] = 4096
            plan = ollama.plan_prompt_context(
                "small-model", [{"role": "system", "content": "instructions"}],
                [{"role": "user", "content": "x" * 20000}],
                num_predict=2048)
        self.assertEqual(plan["num_ctx"], 4096)
        self.assertEqual(plan["model_context_limit"], 4096)
        self.assertGreaterEqual(plan["history_budget_tokens"], 1)

    def test_existing_context_override_is_never_reduced(self):
        ollama._ctx_overrides["test-model"] = 12288
        with mock.patch.object(ollama, "get_max_ctx", return_value=32768), \
             mock.patch.object(ollama, "DEFAULT_NUM_CTX", 4096), \
             mock.patch.object(ollama, "MAX_NUM_CTX", 32768), \
             mock.patch.object(ollama, "NUM_CTX_STEP", 4096):
            plan = ollama.plan_prompt_context(
                "test-model", [{"role": "system", "content": "short"}],
                [{"role": "user", "content": "hi"}], num_predict=256)
        self.assertEqual(plan["num_ctx"], 12288)
