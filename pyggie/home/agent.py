# home/agent.py — Agent mode: loop of model → tools → model … until the task is done.
# The loop PAUSES (and the HTTP stream ends) whenever a tool needs the user's approval;
# state lives in the AgentRun row, and /agent/approve/ resumes it.
import json, os, re, shutil, subprocess, datetime, hashlib
from pathlib import Path
from django.conf import settings
import requests
from . import ollama, plots, context
from .models import Artifact

MAX_STEPS = 15            # hard cap on model calls per run
REPEAT_SAFE = {"web_search", "fetch_page", "read_file", "load_skill", "run_python", "run_shell", *plots.NAMES}   # plots: an identical repeat is not drawn twice
OUT_CHARS = 6000
CONTEXT_CHARS = context.DEFAULT_HISTORY_CHARS
RECENT_MESSAGES = context.RECENT_MESSAGES
SKILL_DIR = Path(__file__).parent / "skills"
HAS_BWRAP = shutil.which("bwrap") is not None

def _fn(name, desc, props, req):
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": req}}}
S = {"type": "string"}

TOOLS = [
    ollama.TOOLS[0], ollama.TOOLS[1],
    _fn("run_python", "Execute Python 3 code in the isolated chat workspace. NO NETWORK ACCESS. Requires explicit user approval for every execution.", {"code": S}, ["code"]),
    _fn("run_shell", "Execute a shell command from the chat workspace. ALWAYS requires explicit user approval for every execution.", {"command": S}, ["command"]),
    _fn("write_file", "Write a text file in the workspace. ALWAYS provide both required arguments: path (a non-empty relative file path) and content (the complete text to write). Do not omit path or use an absolute path.", {"path": S, "content": S}, ["path", "content"]),
    _fn("read_file", "Read a text file from the workspace.", {"path": S}, ["path"]),
    _fn("create_artifact", "Show the user a finished piece of work: a self-contained web page, SVG, Markdown document, Python script or shell script.",
        {"title": S, "kind": {"type": "string", "enum": ["html", "svg", "markdown", "python", "shell"]}, "content": S}, ["title", "kind", "content"]),
    _fn("load_skill", "Load detailed instructions for a skill. Available: " + ", ".join(
        sorted(p.name for p in SKILL_DIR.iterdir() if p.is_dir())) if SKILL_DIR.exists() else "load_skill",
        {"name": S}, ["name"]),
    *plots.TOOLS,             # canonical semantic plotting tools (home/plots.py)
    _fn("finish", "Call when the task is fully done, with a short summary for the user.", {"summary": S}, ["summary"]),
]

AGENT_PROMPT = (
    "\nAGENT MODE. Keep the user's original objective. The transcript is your memory: never repeat completed "
    "searches, computations, writes, plots or explanations; retry only after a failure, with a changed approach. "
    "If a search is empty or errors, don't rephrase and retry: state the limitation and use what you know. "
    "Check numerical calculations, including simple ones, with run_python before stating results; batch them "
    "into one script and print only what's needed. If unchecked, say so. "
    "Use create_artifact for files to keep (kind=python/shell for scripts), write_file for multi-file work. For write_file, always pass both path and content; path must be a non-empty relative path inside the workspace. Never call it with a missing or guessed path. "
    "Attachments are in the workspace. Code runs only after user approval; if denied, adapt without retrying. "
    "run_python has no network. When done, call finish(summary) with a brief, truthful report."
    + plots.PLOT_PROMPT +
    " Never plot with run_python/matplotlib (nothing displays)."
)

def _is_repeat(run, name, args):
    """Detect a repeated idempotent call; the current call is already in run.msgs."""
    if name not in REPEAT_SAFE:
        return False
    key = json.dumps(args, sort_keys=True)
    count = 0
    for message in run.msgs:
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            if (fn.get("name") == name and
                    json.dumps(ollama.parse_args(fn.get("arguments")), sort_keys=True) == key):
                count += 1
    return count > 1


STATE_MARKER = "_pyggie_working_state"
MAX_LEDGER_ENTRIES = 20
MAX_LEDGER_RESULT_CHARS = 8000


def _canonical_tool_args(name, args):
    """Stable fingerprint input without changing case-sensitive code or filesystem paths."""
    def normalize(value, key=""):
        if isinstance(value, dict):
            return {k: normalize(v, k) for k, v in sorted(value.items())}
        if isinstance(value, list):
            return [normalize(v, key) for v in value]
        if isinstance(value, str):
            if key == "query":
                return re.sub(r"\s+", " ", value).strip().casefold()
            if key in {"url", "path"}:
                return value.strip()
            if key == "name":
                return value.strip().casefold()
        return value
    return json.dumps(normalize(args), sort_keys=True, ensure_ascii=False)

def _state_record(run):
    for message in run.msgs:
        if message.get(STATE_MARKER):
            return message
    record = {"role": "system", STATE_MARKER: True, "state": {
        "objective": "", "completed": [], "findings": [], "next_step": "",
        "tool_ledger": []
    }}
    run.msgs.insert(0, record)
    return record


def _working_state(run):
    record = _state_record(run)
    state = record.setdefault("state", {})
    state.setdefault("objective", "")
    state.setdefault("completed", [])
    state.setdefault("findings", [])
    state.setdefault("next_step", "")
    state.setdefault("tool_ledger", [])
    state.setdefault("transcript_summary", "")
    state.setdefault("summarized_count", 0)
    if not state["objective"]:
        first_user = next((m.get("content", "") for m in run.msgs
                           if m.get("role") == "user" and not m.get(STATE_MARKER)), "")
        state["objective"] = first_user[:3000]
    return state


def _record_tool_result(run, name, args, result):
    """Persist a compact, reusable result ledger inside AgentRun.msgs (no schema migration)."""
    state = _working_state(run)
    fingerprint = hashlib.sha256(
        (name + "\0" + _canonical_tool_args(name, args)).encode("utf-8")
    ).hexdigest()
    ledger = state["tool_ledger"]
    ledger.append({
        "fingerprint": fingerprint, "name": name,
        "result": str(result)[:MAX_LEDGER_RESULT_CHARS],
        "ok": not str(result).startswith(("Tool error:", "Plot error:")),
    })
    state["tool_ledger"] = ledger[-MAX_LEDGER_ENTRIES:]
    state["completed"] = (state["completed"] + [name])[-30:]
    state["findings"] = (state["findings"] + [
        {"tool": name, "result": str(result)[:1000]}
    ])[-12:]
    state["next_step"] = "Use the recorded result to advance the original objective; do not repeat completed work."


def _prior_tool_result(run, name, args):
    """Return the actual previous result for an equivalent completed call, if available."""
    state = _working_state(run)
    fingerprint = hashlib.sha256(
        (name + "\0" + _canonical_tool_args(name, args)).encode("utf-8")
    ).hexdigest()
    for entry in reversed(state["tool_ledger"]):
        if entry.get("fingerprint") == fingerprint:
            return entry.get("result", "")
    return None


def _working_state_prompt(run):
    state = _working_state(run)
    snapshot = {
        "original_objective": state["objective"],
        "completed_actions": state["completed"][-15:],
        "key_findings": state["findings"][-8:],
        "next_step": state["next_step"],
        "rule": "Continue from this state. Reuse recorded results; do not redo completed actions."
    }
    return "\n\nPERSISTENT TASK STATE (authoritative across model/tool rounds):\n" + json.dumps(
        snapshot, ensure_ascii=False, separators=(",", ":")
    )



def _agent_memory_boundary(transcript, recent=None):
    """Choose a prefix to summarize without splitting an assistant tool call from its results."""
    if recent is None:
        recent = RECENT_MESSAGES
    boundary = max(0, len(transcript) - recent)
    # If the first retained message is a tool result, include the rest of that
    # tool-result group in the summarized prefix as well.
    while boundary < len(transcript) and transcript[boundary].get("role") == "tool":
        boundary += 1
    return boundary


def _agent_memory_payload(message):
    """Turn one old agent message into bounded, summarizer-friendly text."""
    role = message.get("role", "user")
    content = str(message.get("content") or "")
    if role == "assistant":
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            name = fn.get("name", "unknown")
            args = ollama.parse_args(fn.get("arguments"))
            if isinstance(args, dict):
                args = {
                    key: (value[:1200] + "…[argument excerpted; full call remains in transcript]")
                    if isinstance(value, str) and len(value) > 1200 else value
                    for key, value in args.items()
                }
            content += f"\n[Tool call: {name} {json.dumps(args, ensure_ascii=False)}]"
    elif role == "tool":
        content = f"[Tool result from {message.get('tool_name', 'unknown')}]\n{content[:1200]}"
    return {"role": role, "content": content[:3000]}


def _agent_memory_batches(indexed_payloads, transcript):
    """Yield target-sized batches; a complete tool-call/result group may exceed the target."""
    groups, cursor = [], 0
    while cursor < len(indexed_payloads):
        group = [indexed_payloads[cursor]]
        source = transcript[group[0][0]]
        cursor += 1
        if source.get("role") == "assistant" and source.get("tool_calls"):
            while (cursor < len(indexed_payloads)
                   and transcript[indexed_payloads[cursor][0]].get("role") == "tool"):
                group.append(indexed_payloads[cursor])
                cursor += 1
        groups.append(group)

    batch, size = [], 0
    for group in groups:
        group_size = sum(len(payload["content"]) for _, payload in group)
        if batch and size + group_size > context.BATCH_CHARS:
            yield batch
            batch, size = [], 0
        batch.extend(group)
        size += group_size
    if batch:
        yield batch


def _refresh_agent_memory(run, transcript, model):
    """Incrementally summarize old AgentRun messages without changing its durable transcript.

    The summary and the number of transcript entries it covers live in the existing
    working-state record, so approval pauses/resumes retain the checkpoint without a
    schema migration. The newest message tail and all original messages remain intact.
    """
    state = _working_state(run)
    summary = state.get("transcript_summary", "")
    summarized_count = min(int(state.get("summarized_count", 0)), len(transcript))
    boundary = _agent_memory_boundary(transcript)
    if boundary <= summarized_count:
        return summary, summarized_count, False

    indexed = [
        (index, _agent_memory_payload(message))
        for index, message in enumerate(transcript[summarized_count:boundary], start=summarized_count)
        if message.get("role") != "system"
    ]
    if sum(len(payload["content"]) for _, payload in indexed) < context.REFRESH_MIN_CHARS:
        return summary, summarized_count, False

    changed = False
    for batch in _agent_memory_batches(indexed, transcript):
        updated = ollama.summarize_history(model, summary, [payload for _, payload in batch])
        if not isinstance(updated, str) or len(updated.strip()) < 40:
            break
        summary = updated.strip()[:24000]
        summarized_count = batch[-1][0] + 1
        state["transcript_summary"] = summary
        state["summarized_count"] = summarized_count
        changed = True
    return summary, summarized_count, changed


def _agent_prompt_transcript(transcript, summary, summarized_count):
    """Replace only the summarized prefix with its checkpoint; preserve system context and recent tail."""
    prefix = transcript[:summarized_count]
    retained_system = [message for message in prefix if message.get("role") == "system"]
    recent = transcript[summarized_count:]
    memory = context.memory_message(summary)
    return retained_system + ([memory] if memory else []) + recent



def _research_result_is_empty(name, content):
    """Recognize an empty/failed research result so rephrased retries cannot loop."""
    content = (content or "").strip()
    if content.startswith("Tool error:"):
        return True
    if name == "web_search":
        try:
            result = json.loads(content)
        except (TypeError, ValueError):
            return False
        return isinstance(result, list) and not result
    if name == "fetch_page":
        return content.startswith("Could not read this page.")
    return False


def _research_limit_reached(run, name):
    """Stop research after an empty/failed result, even if the next query is reworded."""
    limits = {"web_search": 2, "fetch_page": 2}
    if name not in limits:
        return False
    prior_results = [
        message.get("content", "")
        for message in run.msgs
        if message.get("role") == "tool" and message.get("tool_name") == name
    ]
    if any(_research_result_is_empty(name, result) for result in prior_results):
        return True
    return len(prior_results) >= limits[name]


def _compact_messages(messages):
    """Compatibility wrapper around the shared prompt-history compactor."""
    return context.compact_messages(messages, budget_chars=CONTEXT_CHARS,
                                    recent=RECENT_MESSAGES)


# Preamble for run_python when no OS sandbox (bwrap) is available: Python-level
# network block. Best-effort (ctypes/raw sockets can bypass it) — which is why
# this mode ALSO requires explicit user approval (see needs_approval).
NET_GUARD = '''import socket
class _Blocked(Exception): pass
def _no(*a, **k): raise _Blocked("Network access is blocked (no OS sandbox installed; network disabled for safety)")
socket.socket = _no
socket.create_connection = _no
socket.getaddrinfo = _no
socket.gethostbyname = _no
socket.gethostbyname_ex = _no
try:
    import ssl; ssl.SSLContext = _no
except Exception:
    pass
src = open("_run.py").read()
exec(compile(src, "_run.py", "exec"), {"__name__": "__main__", "__file__": "_run.py"})
'''

def workspace(chat_id):
    p = Path(settings.BASE_DIR) / "agent_workspaces" / str(chat_id)
    p.mkdir(parents=True, exist_ok=True)
    return p

def copy_to_workspace(chat_id, message):
    """Put text/pdf attachments in the workspace as files (pdf as extracted .txt)."""
    ws = workspace(chat_id)
    for a in message.attachments.all():
        if a.kind == "image": continue
        name = os.path.basename(a.name) + (".txt" if a.kind == "pdf" else "")
        (ws / name).write_text(a.text)


def _safe(ws, rel):
    p = (ws / rel).resolve()
    if ws.resolve() not in p.parents and p != ws.resolve():
        raise ValueError("path escapes workspace")
    return p

def needs_approval(name, args):
    """Script execution requires approval once per AgentRun; other tools follow run.allowed."""
    return name in {"run_shell", "run_python"}

def _clip(s):
    s = s or ""
    return s if len(s) <= OUT_CHARS else s[:OUT_CHARS] + "\n…[truncated]"

def execute(name, args, run):
    if plots.is_plot_tool(name):
        # pure computation, no files and no host access: handled before the workspace is touched
        out, art = plots.run_for_chat(name, args, run.chat_id)
        if art: run.new_artifacts.append(art)     # _process/resume turn this into an "artifact" event
        return out
    ws = workspace(run.chat_id)
    try:
        if "__raw__" in args:
            return "Tool error: arguments were not valid JSON — rewrite the tool call."
        if name == "run_python":
            f = ws / "_run.py"; f.write_text(args["code"])
            if HAS_BWRAP:
                # OS sandbox: no network namespace at all (web/API/localhost unreachable),
                # no other users, no host filesystem outside the workspace.
                cmd = ["bwrap", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                       "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                       "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                       "--bind", str(ws), "/work", "--chdir", "/work",
                       "--unshare-all", "--unshare-net", "--die-with-parent", "python3", "-I", "_run.py"]
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            else:
                # No OS sandbox: Python-level network block (NET_GUARD) + user approval.
                (ws / "_netguard.py").write_text(NET_GUARD)
                r = subprocess.run(["python3", "-I", "_netguard.py"], cwd=ws,
                                   capture_output=True, text=True, timeout=30)
            return _clip(r.stdout + (("\n[stderr]\n" + r.stderr) if r.stderr else "")) or "(no output)"
        if name == "run_shell":
            r = subprocess.run(args["command"], shell=True, cwd=ws, capture_output=True, text=True, timeout=60)
            return _clip(f"[exit {r.returncode}]\n{r.stdout}{r.stderr}")
        if name == "write_file":
            if not isinstance(args, dict):
                return "Tool error: write_file arguments must be an object containing 'path' and 'content'."
            path = args.get("path")
            if not isinstance(path, str) or not path.strip():
                return "Tool error: write_file is missing a valid 'path'. Supply a non-empty relative path (for example: reports/summary.md) and the complete 'content'."
            if not isinstance(args.get("content"), str):
                return "Tool error: write_file is missing valid text 'content'. Supply both 'path' and 'content'."
            path = path.strip()
            try:
                p = _safe(ws, path)
            except ValueError as exc:
                return f"Tool error: invalid write_file path '{path}': {exc}"
            if p == ws.resolve():
                return "Tool error: write_file path must name a file, not the workspace directory."
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(args["content"], encoding="utf-8")
            return f"wrote {path} ({len(args['content'])} chars)"
        if name == "read_file":
            return _clip(_safe(ws, args["path"]).read_text())
        if name == "create_artifact":
            a = Artifact.objects.create(chat_id=run.chat_id, title=args["title"][:200],
                                        kind=args["kind"], content=args["content"])
            run.new_artifacts.append({"id": a.id, "title": a.title, "kind": a.kind})
            return f"artifact #{a.id} shown to the user"
        if name == "load_skill":
            n = re.sub(r"[^a-z0-9_-]", "", args["name"].lower())
            f = SKILL_DIR / n / "SKILL.md"
            return f.read_text() if f.exists() else "No such skill."
        if name == "finish":
            run.done = True; run.summary = args.get("summary", ""); return "ok"
        return ollama.run_tool(name, args)       # web_search / fetch_page
    except subprocess.TimeoutExpired:
        return "Tool error: timed out"
    except Exception as e:
        return f"Tool error: {e}"

def _model_round(model, run, allow_tools=True, allow_thinking=True):
    """One streamed model call. Yields events; returns (text, tool_calls) via run.last."""
    caps = ollama.get_caps(model)
    if not ollama.is_loaded(model):
        yield "status", ollama.load_notice(model)
    system = (ollama.SYSTEM_PROMPT.split("You have two tools")[0] + AGENT_PROMPT +
              f"\nToday's date: {datetime.date.today():%A %d %B %Y}." +
              _working_state_prompt(run))
    # Persistence metadata is stored in AgentRun.msgs but is not an Ollama chat role.
    transcript = [m for m in run.msgs if not m.get(STATE_MARKER)]
    try:
        summary, summarized_count, memory_changed = _refresh_agent_memory(run, transcript, model)
    except Exception as exc:
        summary = _working_state(run).get("transcript_summary", "")
        summarized_count = int(_working_state(run).get("summarized_count", 0))
        memory_changed = False
        ollama.logger.warning("Agent transcript memory update skipped: %s", exc)
        yield "status", f"Agent memory update skipped: {ollama.friendly_error(exc)}"
    if memory_changed:
        yield "status", "Updated compact Agent Mode memory; the full run transcript remains saved."
    prompt_transcript = _agent_prompt_transcript(transcript, summary, summarized_count)
    pressure = context.context_pressure(prompt_transcript)
    if pressure["suggest_new_chat"] and not getattr(run, "context_notice_sent", False):
        run.context_notice_sent = True
        yield "status", ("This conversation is very long. Its full history is saved, but "
                         "starting a new chat with a handoff summary may improve reliability.")
    payload = {"model": model, "stream": True,
               "options": {"temperature": 0.2, "num_predict": 4096},
               "messages": [{"role": "system", "content": system}] + _compact_messages(prompt_transcript)}
    if "thinking" in caps: payload["think"] = allow_thinking
    if allow_tools and "tools" in caps: payload["tools"] = TOOLS
    resp = yield from ollama.open_chat(payload, timeout=(15, 180))   # grows num_ctx on "exceeds context" errors
    try:
        text, calls = [], []
        finish_reason = None
        saw_done = False
        for line in resp.iter_lines():
            if not line: continue
            c = json.loads(line); m = c.get("message", {})
            # Ollama's `thinking` field is private model reasoning, not answer text.
            # Never stream it to the browser: small models often expose raw planning,
            # self-talk and continuation instructions here. The Thinking toggle still
            # controls whether Ollama performs reasoning; the UI shows activity status
            # and tool progress without displaying the private trace.
            if t := m.get("content"): text.append(t); yield "token", t
            for name, frag in ollama.merge_tool_calls(calls, m.get("tool_calls")):
                yield "tool_arg", {"name": name or "", "delta": frag}
            if c.get("done"):
                saw_done = True
                finish_reason = c.get("done_reason")
                break
        for call in calls:
            call["function"]["arguments"] = ollama.parse_args(call["function"].get("arguments"))
        if not saw_done:
            finish_reason = "stream_incomplete"
            ollama.logger.warning("Agent Ollama stream ended without done chunk: model=%s", model)
        else:
            ollama.logger.info("Agent Ollama generation finished: model=%s reason=%s", model, finish_reason)
        run.last_finish_reason = finish_reason
        run.last = ("".join(text), calls)
    finally:
        resp.close()

def _process(run, calls):
    """Run calls in order. If one needs approval, park the rest in run.pending and stop."""
    # Work on a private list: callers may need the original calls after processing.
    calls = list(calls)
    if not hasattr(run, "new_artifacts"):
        run.new_artifacts = []
    while calls:
        call = calls[0]; fn = call["function"]
        args = ollama.parse_args(fn.get("arguments"))
        name = fn["name"]
        calls.pop(0)
        label = next(iter(args.values()), "") if args else ""
        # Block duplicate calls before approval so they cannot trigger another prompt.
        prior_result = _prior_tool_result(run, name, args) if name in REPEAT_SAFE else None
        if prior_result is not None:
            out = ("REUSED PREVIOUS TOOL RESULT (not re-executed):\n" + prior_result)
        elif _is_repeat(run, name, args):
            out = ("This tool call was repeated but its original result is unavailable. "
                   "Do not repeat it again; continue with the evidence already in the transcript.")
        elif needs_approval(name, args) and name not in run.allowed:
            run.pending = [call] + calls
            yield "approval", {"run_id": run.id, "name": name, "args": args}
            return
        elif _research_limit_reached(run, name):
            prior = sum(1 for message in run.msgs
                        if message.get("role") == "tool" and message.get("tool_name") == name)
            run.research_exhausted = True
            out = (f"Research limit reached: {name} has already been used {prior} times. "
                   "This call was NOT executed. Further research is disabled for this run. "
                   "Answer from the evidence already collected, or ask one brief clarifying question.")
        else:
            # Emit "tool" only for a real execution, never for a blocked/repeated call.
            yield "tool", {"name": name, "arg": label}
            out = execute(name, args, run)
        run.msgs.append({"role": "tool", "tool_name": name, "content": out})
        if prior_result is None and not out.startswith("This tool call was repeated"):
            _record_tool_result(run, name, args, out)
        yield "result", {"name": name, "out": out[:1500]}
        if name == "finish" and run.summary:
            yield "token", f"\n\n**Done:** {run.summary}"
        for a in run.new_artifacts: yield "artifact", a
        run.new_artifacts = []
        if name == "finish":
            calls.clear()
            break
    run.pending = []

def drive(run, model):
    """Main loop. Yields events until finished, paused for approval, or out of steps."""
    run.new_artifacts = []
    # resume() may already have executed finish(); never reset its terminal state.
    if run.done:
        run.pending = []
    elif run.pending:
        calls = run.pending; run.pending = []
        yield from _process(run, calls)
        if run.pending: run.save(); return
    while not run.done and run.steps < MAX_STEPS:
        run.steps += 1
        yield "step", run.steps
        try:
            yield from _model_round(model, run, allow_tools=not getattr(run, "research_exhausted", False), allow_thinking=getattr(run, "thinking_enabled", True))
        except Exception as exc:
            yield "error", ollama.friendly_error(exc)
            yield "token", ("\n\nI couldn't complete the remaining steps because the model request failed. "
                            "Completed tool results above are preserved; I stopped rather than retrying in a loop.")
            run.done = True
            break
        text, calls = run.last
        run.msgs.append({"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})})
        # Ollama reports done_reason="length" when generation hits num_predict.
        # The streamed prefix is already visible, so continue without tools and
        # explicitly tell the model not to repeat it. Bound recovery to avoid loops.
        continuation_count = 0
        while (not calls and text.strip()
               and getattr(run, "last_finish_reason", None) in ("length", "max_tokens")
               and continuation_count < 2):
            continuation_count += 1
            run.msgs.append({"role": "user", "content":
                "Your previous answer was cut off by the generation limit. Continue from the exact point where it stopped. "
                "Do not repeat or summarize the text already written; finish the answer naturally. Do not call tools."})
            try:
                yield from _model_round(model, run, allow_tools=False, allow_thinking=getattr(run, "thinking_enabled", True))
                more, more_calls = run.last
            except Exception as exc:
                yield "error", ollama.friendly_error(exc)
                break
            if more.strip():
                text += more
                run.msgs.append({"role": "assistant", "content": more})
            if more_calls:
                break
            if not more.strip() or getattr(run, "last_finish_reason", None) not in ("length", "max_tokens"):
                break
        if not calls:
            if (getattr(run, "last_finish_reason", None) in ("length", "max_tokens")
                    and continuation_count >= 2):
                yield "error", ("The response reached the model's generation limit and could not be fully continued. "
                                "The text above may be incomplete.")
            if getattr(run, "last_finish_reason", None) == "stream_incomplete":
                yield "error", ("The model connection ended before Ollama confirmed that the response was complete. "
                                "The text above may be incomplete; please retry.")
            if not text.strip():
                # Some local reasoning models emit only hidden thinking, then stop.
                # Give them one tool-free chance to answer or ask for clarification.
                run.msgs.append({"role": "user", "content":
                    "Your previous turn produced no user-facing answer. Do not call tools. "
                    "Respond to the original user request directly using the conversation and tool results. "
                    "If the request is ambiguous, ask one concise clarifying question. "
                    "Do not narrate your reasoning or your plan."})
                try:
                    yield from _model_round(model, run, allow_tools=False, allow_thinking=False)
                    recovery, _ = run.last
                except Exception as exc:
                    yield "error", ollama.friendly_error(exc)
                    recovery = ""
                run.msgs.append({"role": "assistant", "content": recovery})
                if not recovery.strip():
                    yield "token", ("I couldn't produce a complete answer from this run. "
                                    "The tool results above are preserved. Please clarify what you mean "
                                    "or retry with a model that reliably produces final answers.")
            run.done = True
            break
        yield from _process(run, calls)
        if run.pending: run.save(); return        # paused
    if not run.done:
        # Step limit reached: force ONE final round without tools so the user
        # always gets a report of what was (and wasn't) completed.
        run.steps += 1
        yield "step", run.steps
        run.msgs.append({"role": "user", "content":
            "You have reached the step limit. WITHOUT calling any tools, tell the user in 2-4 sentences: "
            "what you completed, what is still missing, and where the results are (files or artifacts)."})
        try:
            yield from _model_round(model, run, allow_tools=False, allow_thinking=getattr(run, "thinking_enabled", True))
            text, _ = run.last
        except Exception as exc:
            yield "error", ollama.friendly_error(exc)
            text = ("I reached the agent step limit and the final summary request failed. "
                    "Completed tool results above are preserved, but the task may be incomplete.")
        run.msgs.append({"role": "assistant", "content": text})
        if not text.strip():
            yield "token", "\n\n*(Stopped: step limit reached before the task finished. See the tool activity above for partial results.)*"
    run.status = "done"; run.save()
    yield "done", {"summary": run.summary or ""}

def resume(run, approve, always=False):
    """Apply the user's decision to the first pending call."""
    call = run.pending.pop(0); fn = call["function"]; name = fn["name"]
    args = ollama.parse_args(fn.get("arguments"))
    run.new_artifacts = []
    if approve:
        # Script approval lasts for this AgentRun only, not future runs.
        if name in {"run_shell", "run_python"} or always:
            run.allowed = list(set(run.allowed) | {name})
        # same truthful "tool" event as _process(): fired only once execution
        # is actually about to run (approval already granted above).
        yield "tool", {"name": name, "arg": next(iter(args.values()), "") if args else ""}
        out = execute(name, args, run)
    else:
        out = "The user DENIED this action. Do not retry it; choose another approach or explain."
    run.msgs.append({"role": "tool", "tool_name": name, "content": out})
    _record_tool_result(run, name, args, out)
    yield "result", {"name": name, "out": out[:1500]}
    if approve and name == "finish" and run.summary:
        yield "token", f"\n\n**Done:** {run.summary}"
    for a in run.new_artifacts: yield "artifact", a


def list_skills():
    """All skills on disk (name, description, full body) — for the Skills panel."""
    out = []
    if SKILL_DIR.exists():
        for p in sorted(SKILL_DIR.iterdir()):
            if p.is_dir() and (p / "SKILL.md").exists():
                body = (p / "SKILL.md").read_text()
                out.append({"name": p.name,
                            "description": body.strip().splitlines()[0][:200] if body.strip() else "",
                            "body": body})
    return out

def create_skill(name, content):
    """User-created skill: pyggie/home/skills/<name>/SKILL.md. Returns (ok, error)."""
    n = re.sub(r"[^a-z0-9_-]", "", name.lower().strip())
    if not n or len(n) > 40:
        return False, "invalid skill name (use lowercase letters, digits, - or _)"
    if not content.strip():
        return False, "skill instructions are empty"
    d = SKILL_DIR / n
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(content)
    return True, None
