# home/tests.py — run with:  cd pyggie && python manage.py test home
# Covers the graph tools (home/plots.py) and how they are wired into plain chat, agent mode
# and the artifact page. No Ollama or network needed: the Ollama calls are faked.
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from django.conf import settings
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase

from . import agent, ollama, plots, context
from .agent import _compact_messages, _is_repeat, _research_limit_reached
from .models import Artifact, Chat, Message


class AgentContinuityTests(SimpleTestCase):
    def test_compaction_preserves_recent_messages_and_roles(self):
        messages = [
            {"role": "user", "content": "Original task " + ("x" * 20000)},
            {"role": "tool", "tool_name": "web_search", "content": "Evidence " + ("y" * 20000)},
        ] + [{"role": "user", "content": f"recent-{i}"} for i in range(10)]

        compacted = _compact_messages(messages)

        self.assertEqual(len(compacted), len(messages))
        self.assertEqual(compacted[-1], messages[-1])
        self.assertEqual(compacted[-2], messages[-2])
        # The original request is retained in the database, not privileged over
        # the prompt budget. Both old user and tool bodies may be excerpted.
        self.assertNotEqual(compacted[0], messages[0])
        self.assertIn("excerpted", compacted[0]["content"])
        self.assertEqual(compacted[1]["role"], "tool")
        self.assertEqual(compacted[1]["tool_name"], "web_search")
        self.assertIn("excerpted", compacted[1]["content"])
        self.assertLess(len(compacted[1]["content"]), len(messages[1]["content"]))


    def test_token_budget_trims_an_oversized_recent_tail(self):
        messages = [{"role": "user", "content": "recent " + ("x" * 12000)}
                    for _ in range(12)]
        compacted = context.compact_messages(messages, budget_tokens=500, recent=10)
        self.assertLessEqual(context.estimate_tokens(compacted), 500)
        self.assertEqual(len(compacted), len(messages))

    def test_recent_image_payloads_are_not_counted_as_base64_text(self):
        messages = [{"role": "user", "content": "describe this", "images": ["A" * 200000]}]
        self.assertLess(context.estimate_tokens(messages), 2000)
        compacted = context.compact_messages(messages, budget_tokens=2500)
        self.assertIn("images", compacted[-1])

    def test_compaction_does_not_mutate_source_or_tool_metadata(self):
        messages = [{"role": "assistant", "content": "x" * 10000,
                     "tool_calls": [{"id": "call-1", "function": {
                         "name": "run_python", "arguments": {"code": "print(1)"}}}]},
                    {"role": "tool", "tool_name": "run_python", "content": "y" * 10000}]
        original = json.loads(json.dumps(messages))
        compacted = context.compact_messages(messages, budget_tokens=300)
        self.assertEqual(messages, original)
        self.assertEqual(compacted[0]["tool_calls"], messages[0]["tool_calls"])
        self.assertEqual(compacted[1]["tool_name"], "run_python")

    def test_repeat_guard_detects_same_read_only_call(self):
        class Run:
            msgs = [
                {"role": "assistant", "tool_calls": [
                    {"function": {"name": "web_search", "arguments": {"query": "RC circuit"}}}
                ]},
                {"role": "assistant", "tool_calls": [
                    {"function": {"name": "web_search", "arguments": {"query": "RC circuit"}}}
                ]},
            ]

        self.assertTrue(_is_repeat(Run(), "web_search", {"query": "RC circuit"}))
        self.assertFalse(_is_repeat(Run(), "web_search", {"query": "different query"}))
        self.assertFalse(_is_repeat(Run(), "run_python", {"code": "print(1)"}))

    def test_research_limit_stops_semantically_different_searches(self):
        class Run:
            msgs = [
                {"role": "tool", "tool_name": "web_search", "content": "no useful results"},
                {"role": "tool", "tool_name": "web_search", "content": "same idea, rephrased"},
            ]

        self.assertTrue(_research_limit_reached(Run(), "web_search"))
        self.assertFalse(_research_limit_reached(Run(), "fetch_page"))
        self.assertFalse(_research_limit_reached(Run(), "run_python"))


class ConversationMemoryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="memory-test")
        self.chat = Chat.objects.create(user=self.user, title="Memory test")
        # These tests use tiny messages; disable the "enough older text piled up" threshold
        # (it is covered in test_memory.py) so they exercise the checkpoint mechanics.
        from unittest import mock
        patcher = mock.patch.object(context, "REFRESH_MIN_CHARS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_old_turns_become_a_hidden_incremental_checkpoint(self):
        for i in range(12):
            Message.objects.create(chat=self.chat, role="user" if i % 2 == 0 else "ai",
                                   content=f"Important conversation detail {i}")
        calls = []

        def summarize(previous, turns):
            calls.append((previous, turns))
            return "User objective: preserve the important conversation details.\nDecisions: details 0-1."

        summary, through_id, changed = context.refresh_chat_memory(self.chat, summarize)
        self.assertTrue(changed)
        self.assertEqual(through_id, 2)
        self.assertIn("User objective", summary)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.chat.messages.filter(role="memory").count(), 1)

    def test_memory_checkpoint_is_reused_when_no_new_batch_is_ready(self):
        for i in range(12):
            Message.objects.create(chat=self.chat, role="user" if i % 2 == 0 else "ai",
                                   content=f"Turn {i}")
        context.refresh_chat_memory(self.chat, lambda previous, turns: "A sufficiently long summary of the first turns.")
        summary, through_id, changed = context.refresh_chat_memory(
            self.chat, lambda previous, turns: self.fail("should not summarize again"))
        self.assertFalse(changed)
        self.assertTrue(summary)
        self.assertEqual(through_id, 2)


class PlotInstructionTests(SimpleTestCase):
    def test_plot_guidance_requires_explicit_request_or_clear_necessity(self):
        prompt = plots.PLOT_PROMPT.lower()
        self.assertIn("graphing is optional, not the default", prompt)
        self.assertIn("a request to solve, derive, calculate, apply a method", prompt)
        self.assertIn("when unsure, answer without a graph", prompt)
        self.assertIn("plot_function: y=f(x)", prompt)
        self.assertIn("plot_field: z=f(x,y)", prompt)
        self.assertIn("plot_surface: z=f(x,y)", prompt)
        self.assertIn("plot_parametric", prompt)
        descriptions = " ".join(
            tool["function"]["description"].lower() for tool in plots.TOOLS
        )
        self.assertIn("only when", descriptions)
        names = [tool["function"]["name"] for tool in plots.TOOLS]
        self.assertEqual(names, ["plot_function", "plot_field", "plot_surface", "plot_parametric"])
        self.assertEqual(len(names), len(set(names)))


class SemanticPlotSelectionTests(SimpleTestCase):
    def test_function_tool_plots_one_variable(self):
        _, fig, _ = plots.plot_function({"expr": "sin(x)", "x_min": -3, "x_max": 3})
        self.assertEqual(fig["data"][0]["type"], "scatter")

    def test_function_tool_rejects_second_independent_variable_with_guidance(self):
        with self.assertRaisesRegex(plots.PlotError, "use plot_field"):
            plots.plot_function({"expr": "exp(-x^2-y^2)", "x_min": -3, "x_max": 3})

    def test_field_tool_is_a_2d_heatmap(self):
        _, fig, _ = plots.plot_field({"expr": "x^2+y^2", "x_min": -2, "x_max": 2,
                                      "y_min": -2, "y_max": 2})
        self.assertEqual(fig["data"][0]["type"], "contour")
        self.assertNotIn("scene", fig["layout"])

    def test_surface_tool_is_a_3d_surface(self):
        _, fig, _ = plots.plot_surface({"expr": "x^2+y^2", "x_min": -2, "x_max": 2,
                                        "y_min": -2, "y_max": 2})
        self.assertEqual(fig["data"][0]["type"], "surface")
        self.assertIn("scene", fig["layout"])

    def test_parametric_tool_uses_t(self):
        _, fig, _ = plots.plot_parametric({"x": "cos(t)", "y": "sin(t)",
                                           "t_min": 0, "t_max": "2*pi"})
        self.assertEqual(fig["data"][0]["type"], "scatter")

    def test_legacy_names_remain_available_for_saved_runs(self):
        self.assertTrue(plots.is_plot_tool("plot_2d"))
        self.assertTrue(plots.is_plot_tool("plot_3d"))
        self.assertTrue(plots.is_plot_tool("plot_curve"))
        self.assertEqual(plots.NAMES["plot_2d"], plots.plot_2d)


def build(name, args):
    """Run a plot tool and return its figure; also checks the figure is strict JSON (no NaN)."""
    title, fig, summary = plots.NAMES[name](args)
    json.dumps(fig, allow_nan=False)
    return fig


class FormulaSafety(TestCase):
    """Formulas come from the model: anything but plain maths must be refused."""

    EVIL = [
        "__import__('os').system('id')", "().__class__", "x.__class__", "x.real", "open('f')",
        "lambda: 1", "[x for x in (1,)]", "(x for x in [1])", "{1: 2}", "'a'", "b'a'", "1j", "x[0]",
        "sin", "x if 1 else 2", "1 < 2", "x and 1", "not x", "exec('1')", "print(x)", "eval('1')",
        "sin(x, x)", "sin(x=1)", "f(x)", "x @ x", "x // 2", "x := 3", "sin(*x)", "...", "",
        "x" * 400,
    ]

    def test_rejected(self):
        for src in self.EVIL:
            with self.subTest(src=src[:40]):
                with self.assertRaises(plots.PlotError):
                    plots._sample(src, (3,), x=np.arange(3.0))

    def test_plain_maths_works(self):
        x = np.array([0.0, 1.0, 2.0])
        cases = {
            "sin(x)^2 + cos(x)^2": np.ones(3),
            "-x**2": -(x ** 2),                      # unary minus binds looser than **, as in maths
            "y = 2*x": 2 * x,                        # "y =" / "f(x) =" prefixes are accepted
            "f(x) = x + 1": x + 1,
            "e^-x": np.exp(-x),
            "π*x": np.pi * x,
            "x − 1": x - 1,                          # unicode minus
            "atan2(x, 1)": np.arctan2(x, 1),
            "step(x - 1)": np.heaviside(x - 1, 1),
            "3": np.full(3, 3.0),                    # constants are broadcast
        }
        for src, want in cases.items():
            with self.subTest(src=src):
                np.testing.assert_allclose(plots._sample(src, (3,), x=x), want, atol=1e-12)

    def test_huge_power_does_not_hang(self):
        t = time.time()
        with self.assertRaises(plots.PlotError):                  # all inf -> "no finite values"
            plots.plot_2d({"exprs": ["9**9**9"], "x_min": 0, "x_max": 1})
        self.assertLess(time.time() - t, 2)

    def test_names_are_per_tool(self):
        with self.assertRaises(plots.PlotError):                  # plot_2d has no variable y
            plots.plot_2d({"exprs": ["x*y"], "x_min": 0, "x_max": 1})


class Plot2D(TestCase):
    def test_two_curves(self):
        fig = build("plot_2d", {"exprs": ["sin(x)", "cos(x)"], "x_min": 0, "x_max": 6})
        self.assertEqual([t["name"] for t in fig["data"]], ["sin(x)", "cos(x)"])
        self.assertEqual(len(fig["data"][0]["x"]), plots.N2)
        self.assertTrue(all(-1 <= v <= 1 for v in fig["data"][0]["y"]))
        self.assertTrue(fig["layout"]["showlegend"])

    def test_range_formulas_and_single_string(self):
        fig = build("plot_2d", {"exprs": "sin(x); cos(x)", "x_min": "-2*pi", "x_max": "2*pi"})
        self.assertEqual(len(fig["data"]), 2)
        self.assertAlmostEqual(fig["data"][0]["x"][0], -2 * np.pi, places=4)

    def test_tan_is_cut_at_the_poles(self):
        y = build("plot_2d", {"exprs": ["tan(x)"], "x_min": -3.14159, "x_max": 3.14159})["data"][0]["y"]
        self.assertIn(None, y)
        for a, b in zip(y, y[1:]):
            if a is not None and b is not None and a * b < 0:
                self.assertLess(abs(a - b), 5)        # no false vertical line through a pole

    def test_reciprocal_has_gap(self):
        y = build("plot_2d", {"exprs": ["1/x"], "x_min": -5, "x_max": 5})["data"][0]["y"]
        for a, b in zip(y, y[1:]):
            if a is not None and b is not None:
                self.assertFalse(a < 0 < b and abs(a - b) > 5)

    def test_y_crop(self):
        fig = build("plot_2d", {"exprs": ["x"], "x_min": 0, "x_max": 9, "y_min": -2, "y_max": 2})
        self.assertEqual(fig["layout"]["yaxis"]["range"], [-2, 2])

    def test_summary_describes_curve(self):
        _, _, s = plots.plot_2d({"exprs": ["sin(x)"], "x_min": 0, "x_max": 6.2832})
        self.assertIn("sin(x)", s)
        self.assertIn("from -1", s)

    def test_bad_arguments(self):
        bad = [
            {"exprs": ["x"], "x_min": 1, "x_max": 1},
            {"exprs": ["x"], "x_min": 0},
            {"exprs": ["x"], "x_min": 0, "x_max": 1e9},
            {"exprs": ["x"], "x_min": 0, "x_max": 1, "y_min": 0},
            {"exprs": ["x"], "x_min": 0, "x_max": 1, "y_min": 2, "y_max": 1},
            {"exprs": ["x"] * 7, "x_min": 0, "x_max": 1},
            {"exprs": [], "x_min": 0, "x_max": 1},
            {"exprs": ["sqrt(-1-x^2)"], "x_min": 0, "x_max": 1},      # undefined everywhere
            {"exprs": ["x"], "x_min": "x", "x_max": 1},               # range limits cannot use variables
            {"exprs": ["x"], "x_min": True, "x_max": 1},
        ]
        for args in bad:
            with self.subTest(args=args):
                with self.assertRaises(plots.PlotError):
                    plots.plot_2d(args)


class Plot3D(TestCase):
    def test_surface_orientation(self):
        d = build("plot_3d", {"expr": "x + 10*y", "x_min": 0, "x_max": 1, "y_min": 0, "y_max": 2})["data"][0]
        self.assertEqual(d["type"], "surface")
        self.assertEqual((len(d["y"]), len(d["x"]), len(d["z"]), len(d["z"][0])), (plots.N3,) * 4)
        # z[row j][column i] = f(x_i, y_j)
        self.assertAlmostEqual(d["z"][2][5], d["x"][5] + 10 * d["y"][2], places=4)

    def test_contour_and_gaps(self):
        fig = build("plot_3d", {"expr": "sqrt(1 - x^2 - y^2)", "x_min": -1.5, "x_max": 1.5,
                                 "y_min": -1.5, "y_max": 1.5, "style": "contour"})
        d = fig["data"][0]
        self.assertEqual(d["type"], "contour")
        self.assertTrue(any(v is None for row in d["z"] for v in row))     # outside the disc: undefined
        self.assertNotIn("scene", fig["layout"])

    def test_bad_arguments(self):
        base = {"expr": "x*y", "x_min": 0, "x_max": 1, "y_min": 0, "y_max": 1}
        for patch in ({"style": "wireframe"}, {"y_min": None}, {"expr": ["x", "y"]}, {"expr": "z"}):
            with self.subTest(patch=patch):
                with self.assertRaises(plots.PlotError):
                    plots.plot_3d({**base, **patch})


class PlotCurve(TestCase):
    def test_circle_2d(self):
        fig = build("plot_curve", {"x": "cos(t)", "y": "sin(t)", "t_min": 0, "t_max": "2*pi"})
        d = fig["data"][0]
        self.assertEqual(d["type"], "scatter")
        self.assertTrue(all(abs(x * x + y * y - 1) < 1e-4 for x, y in zip(d["x"], d["y"])))
        self.assertEqual(fig["layout"]["yaxis"]["scaleanchor"], "x")       # round circle

    def test_helix_3d(self):
        d = build("plot_curve", {"x": "cos(t)", "y": "sin(t)", "z": "t/5", "t_min": 0, "t_max": 20})["data"][0]
        self.assertEqual(d["type"], "scatter3d")
        self.assertEqual(len(d["z"]), plots.NCURVE)

    def test_bad_arguments(self):
        for args in ({"x": "t", "t_min": 0, "t_max": 1}, {"x": "t", "y": "x", "t_min": 0, "t_max": 1},
                     {"x": "t", "y": "t", "t_min": 1, "t_max": 0}):
            with self.subTest(args=args):
                with self.assertRaises(plots.PlotError):
                    plots.plot_curve(args)


class Wiring(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("a", password="pw")
        self.chat = Chat.objects.create(user=self.user, title="t")

    def test_run_for_chat_stores_artifact(self):
        out, art = plots.run_for_chat("plot_2d", {"exprs": ["sin(x)"], "x_min": 0, "x_max": 3}, self.chat.id)
        self.assertEqual(art["kind"], "plot")
        stored = Artifact.objects.get(id=art["id"])
        self.assertEqual((stored.chat_id, stored.kind), (self.chat.id, "plot"))
        self.assertEqual(len(json.loads(stored.content)["data"]), 1)
        self.assertIn("shown to the user", out)

    def test_run_for_chat_errors_come_back_as_text(self):
        for args, chat_id in (({"exprs": ["__import__('os')"], "x_min": 0, "x_max": 1}, self.chat.id),
                              ({"exprs": ["x"], "x_min": 0, "x_max": 1}, None),
                              ({"__raw__": "{oops"}, self.chat.id), ([], self.chat.id)):
            out, art = plots.run_for_chat("plot_2d", args, chat_id)
            self.assertIsNone(art)
            self.assertTrue(out.startswith("Plot error"), out)
        self.assertEqual(Artifact.objects.count(), 0)

    def test_artifact_page(self):
        _, art = plots.run_for_chat("plot_3d", {"expr": "sin(x)*cos(y)", "x_min": -3, "x_max": 3,
                                                "y_min": -3, "y_max": 3}, self.chat.id)
        self.client.force_login(self.user)
        r = self.client.get(f"/artifact/{art['id']}/")
        page = r.content.decode()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r["Content-Type"].startswith("text/html"))
        self.assertIn("sandbox allow-scripts", r["Content-Security-Policy"])
        self.assertIn("plotly.js-dist-min", page)
        data = re.search(r'id="fig">(.*?)</script>', page, re.S).group(1)
        self.assertEqual(json.loads(data)["data"][0]["type"], "surface")
        # chat reload lists it, so it comes back after a refresh
        self.assertEqual(self.client.get(f"/chat/{self.chat.id}/").json()["artifacts"][0]["kind"], "plot")

    def test_artifact_page_other_user_404(self):
        _, art = plots.run_for_chat("plot_2d", {"exprs": ["x"], "x_min": 0, "x_max": 1}, self.chat.id)
        User.objects.create_user("b", password="pw")
        self.client.login(username="b", password="pw")
        self.assertEqual(self.client.get(f"/artifact/{art['id']}/").status_code, 404)

    def test_page_cannot_be_broken_out_of(self):
        page = plots.render_page("</title><script>x()</script>",
                                 json.dumps({"data": [{"name": "</script><script>x()</script>"}], "layout": {}}))
        self.assertEqual(page.count("</script>"), 3)            # only our own three script tags
        self.assertNotIn("<script>x()", page)

    def test_agent_execute_and_process(self):
        run = SimpleNamespace(id=1, chat_id=self.chat.id, msgs=[], allowed=[], pending=[],
                              new_artifacts=[], summary="", done=False)
        call = {"function": {"name": "plot_2d", "arguments": {"exprs": ["x^2"], "x_min": -2, "x_max": 2}}}
        events = list(agent._process(run, [call]))
        self.assertEqual([k for k, _ in events], ["tool", "result", "artifact"])
        self.assertEqual(events[2][1]["kind"], "plot")
        self.assertFalse(agent.needs_approval("plot_2d", {}))
        self.assertFalse((Path(settings.BASE_DIR) / "agent_workspaces" / str(self.chat.id)).exists())
        names = {t["function"]["name"] for t in agent.TOOLS}
        self.assertTrue({"plot_function", "plot_field", "plot_surface", "plot_parametric", "finish"} <= names)
        self.assertFalse({"plot_2d", "plot_3d", "plot_curve"} & names)

    def test_agent_does_not_redraw_identical_plot(self):
        args = {"exprs": ["x"], "x_min": 0, "x_max": 1}
        call = {"function": {"name": "plot_2d", "arguments": args}}
        run = SimpleNamespace(msgs=[{"role": "assistant", "tool_calls": [call, call]}])
        self.assertTrue(agent._is_repeat(run, "plot_2d", args))

    def test_plain_chat_stream_draws_plot(self):
        class Resp:
            ok = True
            def __init__(self, *chunks): self.chunks = chunks
            def iter_lines(self): return (json.dumps(c).encode() for c in self.chunks)
            def close(self): pass
        plot_call = {"function": {"name": "plot_2d",
                                  "arguments": {"exprs": ["sin(x)"], "x_min": 0, "x_max": 6}}}
        responses = [Resp({"message": {"tool_calls": [plot_call]}, "done": True}),
                     Resp({"message": {"content": "It oscillates."}, "done": True})]
        with mock.patch.object(ollama, "get_caps", return_value=("completion", "tools")), \
             mock.patch.object(ollama, "is_loaded", return_value=True), \
             mock.patch.object(ollama.requests, "post", side_effect=responses) as post:
            events = list(ollama.chat_stream("m", [{"role": "user", "content": "plot sin"}], chat_id=self.chat.id))
        # tool -> result (closes the notice in the page) -> artifact -> answer, the same order as agent mode
        self.assertEqual([k for k, _ in events], ["tool", "result", "artifact", "token"])
        self.assertEqual(events[1][1]["name"], "plot_2d")
        self.assertIn("Plotted", events[1][1]["out"])
        first, second = (c.kwargs["json"] for c in post.call_args_list)
        plot_names = {t["function"]["name"] for t in first["tools"]}
        self.assertTrue({"plot_function", "plot_field", "plot_surface", "plot_parametric"} <= plot_names)
        self.assertFalse({"plot_2d", "plot_3d", "plot_curve"} & plot_names)  # legacy aliases stay internal
        self.assertIn("Plotted", second["messages"][-1]["content"])          # the model gets a summary back
        self.assertEqual(Artifact.objects.filter(chat=self.chat, kind="plot").count(), 1)

    def test_plain_chat_closes_every_tool_with_a_result(self):
        """Regression: plain chat sent "tool" but never "result", so the page left the notice on "running…"."""
        class Resp:
            ok = True
            def __init__(self, *chunks): self.chunks = chunks
            def iter_lines(self): return (json.dumps(c).encode() for c in self.chunks)
            def close(self): pass
        search = {"function": {"name": "web_search", "arguments": {"query": "rc circuit"}}}
        responses = [Resp({"message": {"tool_calls": [search]}, "done": True}),
                     Resp({"message": {"content": "ok"}, "done": True})]
        with mock.patch.object(ollama, "get_caps", return_value=("completion", "tools")), \
             mock.patch.object(ollama, "is_loaded", return_value=True), \
             mock.patch.object(ollama, "run_tool", return_value="[]" + "x" * 3000), \
             mock.patch.object(ollama.requests, "post", side_effect=responses):
            events = list(ollama.chat_stream("m", [{"role": "user", "content": "q"}], chat_id=self.chat.id))
        self.assertEqual([k for k, _ in events], ["tool", "result", "token"])
        self.assertEqual(events[1][1]["name"], "web_search")
        self.assertLessEqual(len(events[1][1]["out"]), 1500)             # clipped like agent mode

    def test_no_plot_prompt_without_tool_support(self):
        class Resp:
            ok = True
            def iter_lines(self): return iter([json.dumps({"message": {"content": "hi"}, "done": True}).encode()])
            def close(self): pass
        with mock.patch.object(ollama, "get_caps", return_value=("completion",)), \
             mock.patch.object(ollama, "is_loaded", return_value=True), \
             mock.patch.object(ollama.requests, "post", return_value=Resp()) as post:
            list(ollama.chat_stream("m", [{"role": "user", "content": "hi"}], chat_id=self.chat.id))
        sent = post.call_args.kwargs["json"]
        self.assertNotIn("tools", sent)
        self.assertNotIn("plot_2d", sent["messages"][0]["content"])


    def test_script_execution_requires_approval_once_per_run(self):
        self.assertTrue(agent.needs_approval("run_python", {"code": "print(1)"}))
        self.assertTrue(agent.needs_approval("run_shell", {"command": "echo hi"}))
        run = SimpleNamespace(msgs=[], allowed=[], pending=[], chat_id=self.chat.id,
                              new_artifacts=[], id=1)
        calls = [{"function": {"name": "run_python", "arguments": {"code": "print(1)"}}}]
        events = list(agent._process(run, calls))
        self.assertEqual([kind for kind, _ in events], ["approval"])
        self.assertEqual(run.pending, calls)
        run.allowed.append("run_python")
        run.pending = []
        run.msgs.append({"role": "assistant", "tool_calls": [{"function": {
            "name": "run_python", "arguments": {"code": "print(1)"}}}]})
        with mock.patch.object(agent, "execute", return_value="1") as execute:
            events = list(agent._process(run, [{"function": {
                "name": "run_python", "arguments": {"code": "print(2)"}}}]))
        self.assertFalse(any(kind == "approval" for kind, _ in events))
        execute.assert_called_once()

    def test_script_artifact_kinds_are_supported(self):
        for kind in ("python", "shell"):
            with self.subTest(kind=kind):
                artifact = Artifact.objects.create(chat=self.chat, title="example", kind=kind,
                                                   content="echo hello" if kind == "shell" else "print('hello')")
                self.assertEqual(artifact.kind, kind)

    def test_delete_chat_is_owner_scoped_and_cascades(self):
        _, art = plots.run_for_chat("plot_2d", {"exprs": ["x"], "x_min": 0, "x_max": 1}, self.chat.id)
        self.client.force_login(self.user)
        response = self.client.post(f"/chat/{self.chat.id}/delete/")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Chat.objects.filter(id=self.chat.id).exists())
        self.assertFalse(Artifact.objects.filter(id=art["id"]).exists())

    def test_cannot_delete_another_users_chat(self):
        other = User.objects.create_user("other", password="pw")
        chat = Chat.objects.create(user=other, title="private")
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(f"/chat/{chat.id}/delete/").status_code, 404)


class ModelCapabilityFailureTests(SimpleTestCase):
    @mock.patch("home.ollama.get_caps", side_effect=RuntimeError(
        'Ollama 500: unsupported tensor "output.weight" size overflows'))
    @mock.patch("home.ollama.requests.get")
    def test_broken_model_does_not_break_model_listing(self, get, get_caps):
        get.return_value.ok = True
        get.return_value.json.return_value = {
            "models": [{"name": "broken-model:latest"}]
        }

        models = ollama.get_models()

        self.assertEqual(len(models), 1)
        self.assertEqual(models[0]["name"], "broken-model:latest")
        self.assertEqual(models[0]["caps"], [])
        self.assertIn("size overflows", models[0]["caps_error"])



class AgentThinkingPrivacyTests(SimpleTestCase):
    def test_private_thinking_is_not_emitted_to_the_ui(self):
        class Resp:
            def iter_lines(self):
                chunk = {
                    "message": {
                        "thinking": "I need to reconstruct the previous answer and quote it.",
                        "content": "Here is the continuation.",
                    },
                    "done": True,
                    "done_reason": "stop",
                }
                return iter([json.dumps(chunk).encode()])
            def close(self):
                pass

        def fake_open_chat(payload, **kwargs):
            if False:
                yield None
            self_payload.append(payload)
            return Resp()

        self_payload = []
        run = SimpleNamespace(msgs=[{"role": "user", "content": "Continue."}])
        with (
            mock.patch.object(ollama, "get_caps", return_value=("completion", "thinking")),
            mock.patch.object(ollama, "is_loaded", return_value=True),
            mock.patch.object(ollama, "open_chat", side_effect=fake_open_chat),
        ):
            events = list(agent._model_round("test-model", run, allow_thinking=True))

        self.assertFalse(any(kind == "thinking" for kind, _ in events))
        self.assertIn(("token", "Here is the continuation."), events)
        self.assertTrue(self_payload[0]["think"])



class OllamaContextBudgetTests(SimpleTestCase):
    def setUp(self):
        self.original_overrides = dict(ollama._ctx_overrides)
        ollama._ctx_overrides.clear()

    def tearDown(self):
        ollama._ctx_overrides.clear()
        ollama._ctx_overrides.update(self.original_overrides)

    def test_open_chat_reserves_prompt_and_output_context(self):
        payload = {
            "model": "budget-test",
            "messages": [{"role": "user", "content": "A long prompt"}],
            "options": {"num_predict": 4096},
        }
        response = SimpleNamespace(ok=True, close=lambda: None)
        with (
            mock.patch.object(ollama.context, "estimate_tokens", return_value=3000),
            mock.patch.object(ollama, "get_max_ctx", return_value=16384),
            mock.patch.object(ollama.requests, "post", return_value=response),
        ):
            stream = ollama.open_chat(payload)
            events = []
            while True:
                try:
                    events.append(next(stream))
                except StopIteration as stopped:
                    result = stopped.value
                    break

        self.assertIs(result, response)
        self.assertEqual(payload["options"]["num_ctx"], 8192)
        self.assertEqual(ollama._ctx_overrides["budget-test"], 8192)
        self.assertTrue(any(kind == "status" for kind, _ in events))

    def test_open_chat_refuses_to_exceed_model_context_limit(self):
        payload = {
            "model": "small-context",
            "messages": [{"role": "user", "content": "A long prompt"}],
            "options": {"num_predict": 4096},
        }
        with (
            mock.patch.object(ollama.context, "estimate_tokens", return_value=3000),
            mock.patch.object(ollama, "get_max_ctx", return_value=4096),
            mock.patch.object(ollama.requests, "post") as post,
        ):
            stream = ollama.open_chat(payload)
            with self.assertRaises(ollama.ContextTooLarge):
                next(stream)
        post.assert_not_called()

    def test_chat_stream_warns_when_bounded_continuations_still_hit_limit(self):
        class Resp:
            def iter_lines(self):
                chunk = {
                    "message": {"content": "partial answer"},
                    "done": True,
                    "done_reason": "length",
                }
                return iter([json.dumps(chunk).encode()])
            def close(self):
                pass

        def fake_open_chat(payload, **kwargs):
            if False:
                yield None
            return Resp()

        with (
            mock.patch.object(ollama, "get_caps", return_value=("completion",)),
            mock.patch.object(ollama, "is_loaded", return_value=True),
            mock.patch.object(ollama, "open_chat", side_effect=fake_open_chat),
        ):
            events = list(ollama.chat_stream("test-model", [{"role": "user", "content": "Explain"}]))

        tokens = "".join(value for kind, value in events if kind == "token")
        self.assertIn("Response may be incomplete", tokens)
        self.assertEqual(sum(kind == "token" and value == "partial answer" for kind, value in events), 3)

    def test_agent_warns_when_bounded_continuations_still_hit_limit(self):
        def fake_model_round(model, run, **kwargs):
            run.last = ("partial answer", [])
            run.last_finish_reason = "length"
            yield "token", "partial answer"

        run = SimpleNamespace(
            id=42, msgs=[], steps=0, done=False, pending=[], allowed=[],
            status="running", save=lambda: None, thinking_enabled=False,
        )
        with mock.patch.object(agent, "_model_round", side_effect=fake_model_round):
            events = list(agent.drive(run, "test-model"))

        tokens = "".join(value for kind, value in events if kind == "token")
        self.assertIn("Response may be incomplete", tokens)
        self.assertEqual(sum(kind == "token" and value == "partial answer" for kind, value in events), 3)
