"""Simulation: does Clankr's chat compression keep prompts inside budget?
Run from pyggie/:  python <this file>.  Fake Ollama; nothing real is called."""
import json, os, sys
sys.path.insert(0, os.getcwd())
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pyggie.settings")
import django
django.setup()
from django.db import connection
from django.test.utils import setup_test_environment
setup_test_environment()
connection.creation.create_test_db(verbosity=0)

from django.contrib.auth.models import User
from home import context, ollama, agent, plots
from home.models import Chat, Message

BUDGET = context.DEFAULT_HISTORY_TOKENS
tok = context.estimate_tokens
print(f"budget={BUDGET} tokens, recent={context.RECENT_MESSAGES}\n")

# ---- E1: does compaction destroy the semantic memory? -------------------------
print("E1: memory summary vs compaction")
for mem_chars, recent_chars in [(6000, 1500), (6000, 3000), (6000, 5000)]:
    mem = context.memory_message("S" * mem_chars)
    recent = [{"role": "user" if i % 2 == 0 else "assistant", "content": "x" * recent_chars} for i in range(10)]
    msgs = [mem] + recent
    out = context.compact_messages(msgs)
    kept = len(out[0]["content"]) if out and out[0].get("role") == "system" else 0
    print(f"  memory={mem_chars}c recent=10x{recent_chars}c  before={tok(msgs)}t after={tok(out)}t "
          f"memory_kept={kept}c ({'CLIPPED' if kept < len(mem['content']) else 'intact'})")

# ---- E2: agent-style transcript with big tool-call arguments ------------------
print("\nE2: agent transcript (1 user msg, many tool rounds, script args in tool_calls)")
for rounds, script in [(10, 500), (30, 2000), (60, 3000)]:
    t = [{"role": "user", "content": "Solve the task"}]
    for i in range(rounds):
        t.append({"role": "assistant", "content": "",
                  "tool_calls": [{"function": {"name": "run_script", "arguments": {"code": "print(1)\n" * (script // 9)}}}]})
        t.append({"role": "tool", "tool_name": "run_script", "content": "o" * 4000})
    out = agent._compact_messages(t)
    print(f"  rounds={rounds} script={script}c  before={tok(t)}t after={tok(out)}t "
          f"{'OVER BUDGET' if tok(out) > BUDGET else 'ok'}")

# ---- E3: what the budget does NOT count --------------------------------------
print("\nE3: fixed overhead outside the budget")
sysp = ollama.SYSTEM_PROMPT + plots.PLOT_PROMPT
tools_json = json.dumps(ollama.TOOLS + plots.TOOLS)
agent_tools = json.dumps(agent.TOOLS)
print(f"  chat system+plot prompt={len(sysp)}c (~{int(len(sysp)/3.5)}t), chat tool schemas={len(tools_json)}c (~{int(len(tools_json)/3.5)}t)")
print(f"  agent tool schemas={len(agent_tools)}c (~{int(len(agent_tools)/3.5)}t), agent prompt={len(agent.AGENT_PROMPT)}c")
over = int((len(sysp) + len(tools_json)) / 3.5)
print(f"  worst case prompt = {BUDGET} history + ~{over} fixed + 4096 reply = ~{BUDGET+over+4096} ctx needed (Ollama default 4096)")

# ---- E4: full pipeline over a long chat, with a fake Ollama ------------------
print("\nE4: 60-turn chat through refresh_chat_memory + compaction, fake Ollama (default ctx 4096)")
calls = {"ok": 0, "fail400": 0, "truncated": 0}
class R:
    def __init__(s, ok, status, text, js=None): s.ok, s.status_code, s.text, s._js = ok, status, text, js
    def json(s): return s._js
def fake_post(url, json=None, **kw):
    if json is not None and not json.get("stream", True) and "/api/chat" in url:
        prompt = json["messages"][0]["content"]
        need = int(len(prompt) / 3.5)
        ctx = json.get("options", {}).get("num_ctx", 4096)
        if need > ctx:
            calls["fail400"] += 1
            return R(False, 400, f"request ({need} tokens) exceeds the available context size ({ctx} tokens), try increasing it")
        cap = json["options"]["num_predict"]
        want = 3000 * 6   # a model asked for "1,500-3,000 words" wants ~18k chars
        out = ("M" * min(want, int(cap * 3.5)))
        if want > cap * 3.5: calls["truncated"] += 1
        calls["ok"] += 1
        return R(True, 200, "", {"message": {"content": out}})
    raise AssertionError("unexpected call " + url)
ollama.requests.post = fake_post

user = User.objects.create(username="sim")
chat = Chat.objects.create(user=user, title="sim")
fail_turns, clipped_turns, over_turns = 0, 0, 0
for turn in range(1, 61):
    Message.objects.create(chat=chat, role="user", content="q" * 400)
    before = calls["fail400"]
    try:
        summary, through, _ = context.refresh_chat_memory(
            chat, lambda prev, turns: ollama.summarize_history("sim-model", prev, turns))
    except Exception:
        summary, through = context.load_chat_memory(chat)[:2]
    hist = [{"role": "assistant" if m.role == "ai" else "user", "content": m.content}
            for m in chat.messages.filter(role__in=("user", "ai"), id__gt=through).order_by("id")]
    mem = context.memory_message(summary)
    msgs = ([mem] if mem else []) + hist
    out = context.compact_messages(msgs)
    if calls["fail400"] > before: fail_turns += 1
    if mem and (not out or len(out[0].get("content", "")) < len(mem["content"])): clipped_turns += 1
    if tok(out) > BUDGET: over_turns += 1
    Message.objects.create(chat=chat, role="ai", content="a" * 3500)
print(f"  summarizer calls ok={calls['ok']} failed(400 ctx)={calls['fail400']} output-truncated={calls['truncated']}")
print(f"  turns where summarizer failed={fail_turns}, memory clipped by compaction={clipped_turns}, prompt over budget={over_turns}")
final = context.load_chat_memory(chat)[0]
print(f"  final stored memory={len(final)}c (~{int(len(final)/3.5)}t); ends with: ...{final[-20:]!r}")
