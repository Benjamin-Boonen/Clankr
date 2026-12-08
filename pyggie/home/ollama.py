# home/ollama.py — wrapper for the Ollama API, with tool calling (web search)
import json
import math
import os
import re
import datetime
import logging
from functools import lru_cache

import requests
import trafilatura
from ddgs import DDGS

from . import plots, context

OLLAMA_BASE = "http://localhost:11434"
logger = logging.getLogger(__name__)

MAX_ROUNDS = 5       # max tool-calling rounds per answer
PAGE_CHARS = 6000    # how much of a fetched page the model gets to read

TOOLS = [
    {"type": "function", "function": {
        "name": "web_search",
        "description": "Search the web for current or uncertain facts. Returns titles, URLs and short snippets.",
        "parameters": {"type": "object",
                       "properties": {"query": {"type": "string"}},
                       "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "fetch_page",
        "description": "Read the full text of a URL from search results.",
        "parameters": {"type": "object",
                       "properties": {"url": {"type": "string"}},
                       "required": ["url"]}}},
]

SYSTEM_PROMPT = (
    "Be brief: answer first, in Markdown, only as long as needed. No preamble, repetition, closing offers "
    "or unrequested content. "
    "Use LaTeX only for maths ($inline$, $$display$$); plain text for words, numbers and units. No ASCII-art maths.\n"
    "Use web_search/fetch_page only for needed external or current facts, or when asked to research; never for "
    "maths, reasoning or facts already given. One focused query, at most two pages, no identical calls. "
    "If results fail or are inconclusive, say so and continue. Cite URLs used. Call tools; never write calls as text."
)


def friendly_error(e):
    """Turn an exception into something a human can act on."""
    if isinstance(e, requests.ConnectionError):
        return f"Can't reach Ollama at {OLLAMA_BASE}. Is it running? (try: ollama serve)"
    if isinstance(e, requests.Timeout):
        return "Ollama took too long to respond."
    msg = str(e)
    if "not found" in msg.lower() and "model" in msg.lower():
        return msg + " (pull it with: ollama pull <name>)"
    if "memory" in msg.lower():
        return msg + " (the model may not fit in memory — try a smaller one)"
    return msg or e.__class__.__name__


def _check(resp):
    """Like raise_for_status, but includes Ollama's own error message."""
    if not resp.ok:
        raise RuntimeError(f"Ollama {resp.status_code}: {resp.text}")


# --- Dynamic context window ---------------------------------------------------
# Ollama serves a model with a small default context (often 4096 tokens). A long
# prompt then fails with HTTP 400 "request (N tokens) exceeds the available
# context size (M tokens), try increasing it". open_chat() catches exactly that,
# raises num_ctx just enough, tells the user, and retries. See CONTEXT_AUTO_RESIZE.md.
NUM_CTX_STEP = 4096                                           # num_ctx is rounded up to a multiple of this
DEFAULT_NUM_CTX = max(1, int(os.environ.get("CLANKR_DEFAULT_NUM_CTX", 4096)))
MAX_NUM_CTX = int(os.environ.get("CLANKR_MAX_NUM_CTX", 32768))  # hard ceiling (VRAM!), also capped by the model's own limit
CONTEXT_SAFETY_TOKENS = max(0, int(os.environ.get("CLANKR_CONTEXT_SAFETY_TOKENS", 512)))
MAX_CTX_RETRIES = 3
CTX_ERROR_RE = re.compile(
    r"request \((\d+) tokens?\) exceeds the available context size \((\d+) tokens?\)", re.I)
_ctx_overrides = {}     # model -> num_ctx learned this process; reused so later requests don't fail+reload again
_max_ctx_cache = {}     # model -> the model's trained context length (None = unknown); failures are not cached


class ContextTooLarge(RuntimeError):
    """The prompt cannot fit even in the largest allowed context window."""


def parse_ctx_error(text):
    """(prompt_tokens, available_tokens) from Ollama's context-size error, else None."""
    m = CTX_ERROR_RE.search(text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def get_max_ctx(name):
    """The model's trained context length from /api/show, or None if unknown."""
    if name in _max_ctx_cache:
        return _max_ctx_cache[name]
    try:
        r = requests.post(f"{OLLAMA_BASE}/api/show", json={"model": name}, timeout=10)
        info = r.json().get("model_info", {}) if r.ok else {}
        vals = [v for k, v in info.items() if k.endswith(".context_length") and isinstance(v, int)]
    except Exception:
        return None
    _max_ctx_cache[name] = max(vals) if vals else None
    return _max_ctx_cache[name]


def plan_prompt_context(model, system_messages, history_messages, tools=None,
                        num_predict=4096):
    """Choose a bounded Ollama context window and calculate its history allowance.

    The selected window grows only when the estimated prompt needs it, up to both
    CLANKR_MAX_NUM_CTX and the model's trained context length. The per-process
    override is monotonic so successive turns do not repeatedly reload a model at
    smaller context sizes.
    """
    # get_caps() reads /api/show once per model and caches its trained context
    # length alongside capabilities. Do not issue a second metadata request here.
    model_max = _max_ctx_cache.get(model)
    model_limit = min(MAX_NUM_CTX, model_max or MAX_NUM_CTX)
    current = min(model_limit, max(DEFAULT_NUM_CTX, _ctx_overrides.get(model, 0)))
    history_tokens = min(context.estimate_tokens(history_messages),
                         context.DEFAULT_HISTORY_TOKENS)
    system_tokens = context.estimate_tokens(system_messages) if system_messages else 0
    tool_tokens = (context.estimate_tokens([{
        "role": "system",
        "content": json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
    }]) if tools else 0)
    requested_output = max(0, int(num_predict))
    selected = current
    # Keep a meaningful output allowance on small context models while allowing
    # larger windows to spend up to the caller's requested generation cap.
    for _ in range(4):
        output_reserve = (min(requested_output, max(512, int(selected * 0.25)))
                          if requested_output else 0)
        required = (system_tokens + tool_tokens + history_tokens
                    + output_reserve + CONTEXT_SAFETY_TOKENS)
        wanted = max(current, math.ceil(required / NUM_CTX_STEP) * NUM_CTX_STEP)
        updated = min(model_limit, wanted)
        if updated == selected:
            break
        selected = updated
    output_reserve = (min(requested_output, max(512, int(selected * 0.25)))
                      if requested_output else 0)
    _ctx_overrides[model] = selected
    return context.calculate_history_budget(
        selected, system_messages, tools=tools, output_tokens=output_reserve,
        safety_tokens=CONTEXT_SAFETY_TOKENS
    ) | {"num_ctx": selected, "model_context_limit": model_limit}


def next_num_ctx(model, prompt_tokens, current, num_predict=0):
    """Smallest num_ctx (multiple of NUM_CTX_STEP) holding the prompt plus the reply budget, capped."""
    cap = MAX_NUM_CTX
    if model_max := get_max_ctx(model):
        cap = min(cap, model_max)
    if prompt_tokens >= cap:
        raise ContextTooLarge(
            f"This conversation (~{prompt_tokens:,} tokens) doesn't fit the largest context window "
            f"allowed ({cap:,} tokens). Start a new chat or remove attachments. "
            "(To allow more, raise CLANKR_MAX_NUM_CTX if your GPU has the memory.)")
    want = prompt_tokens + (num_predict or 0)
    new = min(cap, math.ceil(want / NUM_CTX_STEP) * NUM_CTX_STEP)
    if new <= current:
        raise ContextTooLarge(f"Context window is already at its limit ({current:,} tokens).")
    return new


def open_chat(payload, **kwargs):
    """POST a streaming /api/chat request, growing num_ctx when Ollama says the prompt doesn't fit.

    Use as `resp = yield from open_chat(payload, ...)` inside an event generator: it yields
    ("status", text) events while resizing and returns the open response. Mutates
    payload["options"]["num_ctx"]. Other Ollama errors raise RuntimeError as before.
    """
    model = payload["model"]
    options = payload.setdefault("options", {})
    if model in _ctx_overrides:
        options["num_ctx"] = max(options.get("num_ctx", 0), _ctx_overrides[model])
    for attempt in range(MAX_CTX_RETRIES + 1):
        resp = requests.post(f"{OLLAMA_BASE}/api/chat", json=payload, stream=True, **kwargs)
        if resp.ok:
            return resp
        body = resp.text
        resp.close()
        found = parse_ctx_error(body)
        if not found or attempt == MAX_CTX_RETRIES:
            raise RuntimeError(f"Ollama {resp.status_code}: {body}")
        needed, available = found
        new = next_num_ctx(model, needed, max(available, options.get("num_ctx", 0)),
                           options.get("num_predict", 0))
        yield "status", (f"Context window too small ({needed:,} tokens needed, {available:,} available). "
                         f"Reloading the model with {new:,} — slower this once…")
        options["num_ctx"] = _ctx_overrides[model] = new
        logger.info("Raised num_ctx for %s: %s -> %s (prompt %s tokens)", model, available, new, needed)


@lru_cache(maxsize=None)
def get_caps(name):
    """Capabilities and trained context length from one /api/show request."""
    r = requests.post(f"{OLLAMA_BASE}/api/show", json={"model": name})
    _check(r)
    data = r.json()
    info = data.get("model_info", {})
    vals = [v for k, v in info.items()
            if k.endswith(".context_length") and isinstance(v, int)]
    _max_ctx_cache[name] = max(vals) if vals else None
    return tuple(data.get("capabilities", []))


VISION_PROMPT = (
    "Describe this image in detail for someone who cannot see it. Transcribe all visible text exactly. "
    "Report objects, people, layout, colours, and any numbers, labels or chart values. Do not speculate beyond what is visible."
)


SUMMARY_PREDICT = 1800   # output cap for one memory update, in tokens (~1,350 words)
SUMMARY_WORDS = 900      # length we ask for; must fit well inside SUMMARY_PREDICT


def _summary_request(model, prompt):
    """One non-streaming memory-update call. Returns (text, truncated).

    Unlike a chat turn this call used to ignore num_ctx, so it ran at Ollama's small
    default and failed with HTTP 400 on long prompts. It now sends a num_ctx that fits
    the prompt plus the reply, reusing the size already learned for this model so the
    model is not reloaded back and forth (COMPRESSION_AUDIT.md finding 3)."""
    options = {"temperature": 0.1, "num_predict": SUMMARY_PREDICT}
    need = int(len(prompt) / 3.5) + SUMMARY_PREDICT
    known = _ctx_overrides.get(model, 0)
    if need > (known or 4096):
        known = min(MAX_NUM_CTX, math.ceil(need / NUM_CTX_STEP) * NUM_CTX_STEP)
        _ctx_overrides[model] = known
    if known:
        options["num_ctx"] = known
    response = requests.post(
        f"{OLLAMA_BASE}/api/chat", timeout=180,
        json={"model": model, "stream": False, "options": options, "think": False,
              "messages": [{"role": "user", "content": prompt}]})
    _check(response)
    data = response.json()
    text = (data.get("message", {}).get("content") or "").strip()
    return text, data.get("done_reason") == "length"


def summarize_history(model, previous_summary, turns):
    """Create an incremental semantic checkpoint using the active local model.

    This is a separate, tool-free request. It must never mutate or replace the source
    transcript; callers persist the result only after a successful response.
    A reply cut off by the output cap is retried once with a shorter target; if it is
    still cut off, it is trimmed back to its last complete line (never stored mid-sentence).
    """
    transcript = json.dumps(turns, ensure_ascii=False, separators=(",", ":"))
    text = ""
    for words in (SUMMARY_WORDS, SUMMARY_WORDS // 2):
        prompt = (
            "Update the conversation memory below using the new chronological turns. "
            "Return ONLY the updated memory in compact Markdown, not a reply to the user. "
            "Preserve the user's goals, explicit constraints/preferences, decisions, corrections, "
            "important facts, named entities, code/API details, completed work, unresolved issues, "
            "and the exact next step where relevant. Remove repetition and obsolete transient details. "
            "Clearly distinguish confirmed facts from hypotheses. Never invent missing information. "
            "Keep useful technical specifics; do not retain greetings or conversational filler. "
            f"Keep it under {words} words in total (shorter when possible); never exceed this.\n\n"
            "EXISTING MEMORY:\n" + (previous_summary or "(none)") +
            "\n\nNEW TURNS (JSON):\n" + transcript
        )
        text, truncated = _summary_request(model, prompt)
        if not truncated:
            return text
    return text.rsplit("\n", 1)[0].strip() if "\n" in text else text


def is_loaded(model):
    """True if Ollama already holds this model in memory (so the first reply is fast).
    Any error counts as loaded: we only announce a slow load when we are sure."""
    try:
        r = requests.get(f"{OLLAMA_BASE}/api/ps", timeout=3)
        return (not r.ok) or any(m.get("name") == model or m.get("model") == model
                                 for m in r.json().get("models", []))
    except Exception:
        return True


def load_notice(model):
    return f"Loading {pretty_name(model)} into memory (the first reply is slower)…"


def describe_image(model, image_b64):
    """Ask a vision model to describe one image (non-streaming). Returns the description text."""
    r = requests.post(f"{OLLAMA_BASE}/api/chat", timeout=300, json={
        "model": model, "stream": False, "options": {"temperature": 0.2},
        "messages": [{"role": "user", "content": VISION_PROMPT, "images": [image_b64]}]})
    _check(r)
    return (r.json().get("message", {}).get("content") or "").strip()


# capability symbols kept on the flat <option> text (Settings copies that text).
# The top-bar picker does not draw these; it groups by family / model / size.
CAP_SYMBOLS = [("thinking", "∿"), ("tools", "⚙"), ("vision", "◉")]   # ∿ thinking · ⚙ tools · ◉ sees images


def _model_token(word):
    """'r1' -> 'R1'; 'coder' -> 'Coder'; '2.5' stays '2.5'."""
    if re.fullmatch(r"[A-Za-z]\d+(?:\.\d+)*", word):
        return word.upper()
    return word[:1].upper() + word[1:]


def split_ollama_name(name):
    """Split an Ollama id into the three picker levels.

    Family is the leading A–Z run, after a namespace/ is stripped.
    Model is the rest of the name (before ':'), or 'Base' when there is none.
    Size is the tag after ':', uppercased; a missing tag or 'latest' is 'Latest'.

    'phi4-mini:4b'        -> Phi / 4 Mini / 4B
    'qwen2.5-coder:7b'    -> Qwen / 2.5 Coder / 7B
    'deepseek-r1:14b'     -> Deepseek / R1 / 14B
    'mistral:7b'          -> Mistral / Base / 7B
    'dolphin-mistral:7b'  -> Dolphin / Mistral / 7B
    'user/foo-bar:Q4_K_M' -> Foo / Bar / Q4_K_M

    family_key is [a-z0-9]+ and matches static/icons/family-<key>.svg.
    """
    base, _, size = name.partition(":")
    if "/" in base:
        base = base.rsplit("/", 1)[-1]
    matched = re.match(r"^([A-Za-z]+)(.*)$", base)
    if matched and matched.group(1):
        family_raw, rest = matched.group(1), matched.group(2).lstrip("-_.")
    else:
        family_raw, rest = "other", base
    family = family_raw[:1].upper() + family_raw[1:]
    if rest:
        model = " ".join(_model_token(w) for w in re.split(r"[-_\s]+", rest) if w) or "Base"
    else:
        model = "Base"
    if not size or size.lower() == "latest":
        size_label = "Latest"
    else:
        size_label = size.upper()
    return {
        "family": family,
        "family_key": re.sub(r"[^a-z0-9]", "", family_raw.lower()) or "other",
        "model": model,
        "size": size_label,
    }


def pretty_name(name):
    """'phi4-mini:4b' -> 'Phi 4 Mini · 4B'; 'gemma4:e3b' -> 'Gemma 4 · E3B'."""
    base, _, size = name.partition(":")
    base = re.sub(r"([a-zA-Z])(\d)", r"\1 \2", base)          # phi4 -> phi 4
    title = " ".join(w[:1].upper() + w[1:] for w in re.split(r"[-_\s]+", base) if w)
    size = size.upper()
    if not size or size == "LATEST":
        return title
    return f"{title} · {size}"


def get_models():
    """[{name, label, tag, caps, family, family_key, model, size}, ...]

    name is the raw Ollama id sent to /send/ and /agent/send/. Do not rename it.
    label + tag are the flat option text. Settings (#defaultModel) copies
    #modelSelect's innerHTML, so both must stay. The top bar reads family /
    family_key / model / size and ignores the joined label.
    """
    resp = requests.get(f"{OLLAMA_BASE}/api/tags")
    _check(resp)
    out = []
    for m in resp.json()['models']:
        # A single model with unsupported/corrupt GGUF metadata must not take
        # down the entire model picker or homepage. Keep it selectable so the
        # user can still see the installed model; without capabilities, the UI
        # simply won't advertise tools/thinking/vision for it.
        caps_error = None
        try:
            caps = get_caps(m['name'])
        except Exception as exc:
            logger.warning("Could not read capabilities for Ollama model %s: %s", m.get('name', '<unknown>'), exc)
            caps = ()
            caps_error = str(exc)
        tag = " ".join(sym for cap, sym in CAP_SYMBOLS if cap in caps)
        has = [cap for cap, _ in CAP_SYMBOLS if cap in caps]      # ['thinking', 'tools', 'vision'] subset
        parts = split_ollama_name(m['name'])
        out.append({
            "name": m["name"],
            "label": f"{parts['family']} · {parts['model']} · {parts['size']}",
            "tag": tag,
            "caps": has,
            "caps_error": caps_error,
            **parts,
        })
    return out


def merge_tool_calls(calls, chunk):
    """Merge streamed tool-call chunks into whole calls (mutates `calls`).
    Ollama streams tool-call arguments as string fragments across chunks; a
    fragment continues the previous call when the name matches, otherwise it
    starts a new call. Complete (dict) arguments always start a new call.
    Yields (name, fragment) so callers can show the arguments as they stream.
    """
    for tc in chunk or []:
        fn = tc.get("function") or {}
        frag, name = fn.get("arguments"), fn.get("name")
        if isinstance(frag, str):
            if calls and calls[-1]["function"].get("name") == name \
                    and isinstance(calls[-1]["function"].get("arguments"), str):
                calls[-1]["function"]["arguments"] += frag
                yield name, frag
            else:
                if frag:
                    yield name, frag
                calls.append({"function": {"name": name, "arguments": frag}})
        else:
            calls.append({"function": {"name": name,
                                       "arguments": frag if frag is not None else {}}})


def parse_args(raw):
    """Normalise tool-call arguments: JSON string -> dict."""
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except Exception:
            return {"__raw__": raw}
    return raw or {}


def _search_web(query, max_results=6):
    """Search with DDGS auto selection, then explicit independent providers.

    DDGS can return [] when its selected provider is blocked/rate-limited without
    raising an exception. Trying explicit providers here keeps that failure inside
    one tool invocation instead of asking the model to rephrase the same search.
    """
    providers = ("duckduckgo", "bing", "yahoo", "wikipedia")
    failures = []
    attempts = (("auto",) + providers)
    for backend in attempts:
        try:
            # A fresh client per backend avoids carrying provider-specific state
            # (such as cookies or challenge responses) into the next attempt.
            hits = DDGS(timeout=10).text(
                query, max_results=max_results, backend=backend
            )
            if hits:
                logger.info(
                    "web_search succeeded: backend=%s results=%d query=%r",
                    backend, len(hits), query[:160]
                )
                return [
                    {"title": h.get("title", ""), "url": h.get("href", ""),
                     "snippet": h.get("body", "")}
                    for h in hits if h.get("href")
                ]
            logger.warning(
                "web_search backend returned no results: backend=%s query=%r",
                backend, query[:160]
            )
        except Exception as exc:
            failures.append(f"{backend}: {type(exc).__name__}: {exc}")
            logger.warning(
                "web_search backend failed: backend=%s query=%r error=%s",
                backend, query[:160], exc
            )
    if failures:
        raise RuntimeError(
            "All web search backends failed or returned no results. "
            + " | ".join(failures[:3])
        )
    return []


def run_tool(name, args):
    try:
        if name == "web_search":
            return json.dumps(_search_web(args["query"]), ensure_ascii=False)
        if name == "fetch_page":
            html = trafilatura.fetch_url(args["url"])
            text = trafilatura.extract(html) if html else None
            return (text or "Could not read this page.")[:PAGE_CHARS]
        return f"Unknown tool {name}"
    except Exception as e:
        logger.exception("Research tool failed: %s", name)
        return f"Tool error: {type(e).__name__}: {e}"


def chat_stream(model, messages, chat_id=None, thinking=True):
    """Stream a chat answer, budgeting history against the active model context.

    Continuations are text-only and bounded: tool rounds remain governed by
    MAX_ROUNDS, while a truncated final answer gets at most two extra calls.
    """
    caps = get_caps(model)
    system = SYSTEM_PROMPT + (plots.PLOT_PROMPT if "tools" in caps else "") + \
        f"\nToday's date: {datetime.date.today():%A %d %B %Y}."
    system_messages = [{"role": "system", "content": system}]
    msgs = [dict(message) for message in messages]
    if not is_loaded(model):
        yield "status", load_notice(model)

    continuation_count = 0
    disable_thinking = not thinking
    round_no = 0
    context_notice_sent = False
    while round_no < MAX_ROUNDS:
        # Continuation calls never get tools: they should finish the current
        # answer, not restart research or perform additional side effects.
        tools = (TOOLS + plots.TOOLS
                 if "tools" in caps and round_no < MAX_ROUNDS - 1
                 and continuation_count == 0 else [])
        plan = plan_prompt_context(model, system_messages, msgs, tools, num_predict=4096)
        pressure = context.context_pressure(
            msgs, budget_tokens=plan["history_budget_tokens"])
        if pressure["suggest_new_chat"] and not context_notice_sent:
            context_notice_sent = True
            yield "status", ("This conversation is very long. Its full history is saved, but "
                             "starting a new chat with a handoff summary may improve reliability.")
        compacted = context.compact_messages(
            msgs, budget_tokens=plan["history_budget_tokens"])
        payload = {
            "model": model,
            "messages": system_messages + compacted,
            "stream": True,
            "options": {"temperature": 0.2,
                        "num_predict": plan["output_reserve_tokens"],
                        "num_ctx": plan["num_ctx"]},
        }
        if "thinking" in caps:
            payload["think"] = not disable_thinking
        if tools:
            payload["tools"] = tools

        resp = yield from open_chat(payload)        # yields a status event if Ollama must resize further
        content, tool_calls = [], []
        finish_reason = None
        saw_done = False
        try:
            for line in resp.iter_lines():
                if not line:
                    continue
                chunk = json.loads(line)
                m = chunk.get("message", {})
                if th := m.get("thinking"):
                    yield "thinking", th
                if token := m.get("content"):
                    content.append(token)
                    yield "token", token
                for name, frag in merge_tool_calls(tool_calls, m.get("tool_calls")):
                    yield "tool_arg", {"name": name, "delta": frag}
                if chunk.get("done"):
                    saw_done = True
                    finish_reason = chunk.get("done_reason")
                    break
        finally:
            resp.close()      # stopping early must drop the connection to Ollama

        if not saw_done:
            logger.warning("Ollama stream ended without a done chunk: model=%s round=%d", model, round_no + 1)
            yield "error", ("The model connection ended before Ollama confirmed that the response was complete. "
                            "The text above may be incomplete; please retry.")
            return
        logger.info("Ollama generation finished: model=%s reason=%s continuation=%d",
                    model, finish_reason, continuation_count)

        text = "".join(content)
        if tool_calls:
            msgs.append({"role": "assistant", "content": text, "tool_calls": tool_calls})
            for call in tool_calls:
                fn = call["function"]
                args = parse_args(fn.get("arguments"))
                label = next(iter(args.values()), "") if args else ""
                yield "tool", {"name": fn["name"], "arg": label}
                art = None
                if plots.is_plot_tool(fn["name"]):
                    out, art = plots.run_for_chat(fn["name"], args, chat_id)
                else:
                    out = run_tool(fn["name"], args)
                msgs.append({"role": "tool", "tool_name": fn["name"], "content": out})
                yield "result", {"name": fn["name"], "out": out[:1500]}
                if art:
                    yield "artifact", art
            round_no += 1
            continue

        # Some reasoning models can spend the whole generation budget on
        # hidden thinking and return no visible answer. Retry once with thinking
        # disabled so the same output budget is available for user-facing text.
        if (not text.strip() and finish_reason in ("length", "max_tokens")
                and "thinking" in caps and not disable_thinking
                and continuation_count < 2):
            continuation_count += 1
            disable_thinking = True
            msgs.append({"role": "user", "content":
                "Give the user-facing answer directly. Do not provide hidden reasoning, a plan, or tool calls. "
                "Answer the original request using the conversation and available evidence."})
            continue

        # No tool calls: this is the user-facing answer. Ollama's final chunk
        # identifies generation-limit stops; do not infer truncation from text.
        if (text.strip() and finish_reason in ("length", "max_tokens")
                and continuation_count < 2):
            msgs.append({"role": "assistant", "content": text})
            continuation_count += 1
            msgs.append({"role": "user", "content":
                "Your previous answer was cut off by the generation limit and it continues below. "
                "Do not repeat or summarize text already written; finish the answer naturally. Do not call tools."})
            # Keep round_no unchanged: continuations are bounded separately
            # and must not consume the tool/research round budget.
            continue
        if finish_reason in ("length", "max_tokens"):
            logger.warning("Ollama answer remains truncated after %d continuations: model=%s",
                           continuation_count, model)
            yield "error", ("The response reached the model's generation limit and could not be fully continued. "
                            "The text above may be incomplete.")
        return
