"""Conversation-memory and prompt-budgeting helpers shared by chat and agent mode.

The database transcript is immutable history. A hidden Message(role="memory") row stores
an incremental semantic checkpoint; it is never exposed in the conversation UI.
"""
import copy
import json
import os

DEFAULT_HISTORY_TOKENS = int(os.environ.get("CLANKR_HISTORY_TOKENS", "10000"))
# Compatibility for agent.py and older callers that still pass a character budget.
DEFAULT_HISTORY_CHARS = DEFAULT_HISTORY_TOKENS * 4
RECENT_MESSAGES = int(os.environ.get("CLANKR_RECENT_MESSAGES", "10"))
MEMORY_SCHEMA = 1
MEMORY_MARKER = "CLANKR_CONVERSATION_MEMORY:"
# Summarize only when the un-summarized older turns are worth it (default: 40% of the
# history budget in characters), not on every turn. See COMPRESSION_AUDIT.md finding 4.
REFRESH_MIN_CHARS = int(os.environ.get("CLANKR_MEMORY_REFRESH_CHARS",
                                       str(int(DEFAULT_HISTORY_TOKENS * 3.5 * 0.4))))
# One summarizer request carries at most this many characters of new turns, so its
# prompt stays far below a small context window (finding 3).
BATCH_CHARS = int(os.environ.get("CLANKR_MEMORY_BATCH_CHARS", "8000"))
TOOL_ARG_CLIP = 600   # chars kept per long string argument of an OLD tool call (finding 2)


def _size(messages):
    # Base64 image bytes are not tokenized as their literal character sequence by
    # multimodal models. Reserve an approximate visual-token allowance instead.
    total = 0
    for message in messages:
        item = dict(message)
        if item.get("images"):
            item["images"] = ["[IMAGE_PAYLOAD]" * 400 for _ in item["images"]]
        total += len(json.dumps(item, ensure_ascii=False))
    return total


def estimate_tokens(messages):
    """Conservative rough estimate including message framing (characters / 3.5)."""
    return max(1, int(_size(messages) / 3.5))


def calculate_history_budget(context_window, system_messages, tools=None,
                             output_tokens=4096, safety_tokens=512,
                             history_limit=None):
    """Calculate the history allowance after reserving the rest of the prompt.

    System instructions and tool schemas are counted separately from conversation
    history. Output and safety reserves are deducted from the active context window;
    the configured history limit remains an upper bound, not a target.
    """
    system_tokens = estimate_tokens(system_messages) if system_messages else 0
    tool_tokens = (estimate_tokens([{
        "role": "system",
        "content": json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
    }]) if tools else 0)
    output_tokens = max(0, int(output_tokens))
    safety_tokens = max(0, int(safety_tokens))
    history_limit = DEFAULT_HISTORY_TOKENS if history_limit is None else max(1, int(history_limit))
    available = max(1, int(context_window) - system_tokens - tool_tokens
                    - output_tokens - safety_tokens)
    history_budget = min(history_limit, available)
    return {
        "history_budget_tokens": history_budget,
        "system_tokens": system_tokens,
        "tool_tokens": tool_tokens,
        "output_reserve_tokens": output_tokens,
        "safety_reserve_tokens": safety_tokens,
        "context_window": int(context_window),
    }


def context_pressure(messages, budget_chars=None, budget_tokens=None):
    """Return pressure metadata; budget_chars remains accepted for older callers."""
    budget = budget_tokens or (max(1, budget_chars // 4) if budget_chars else DEFAULT_HISTORY_TOKENS)
    tokens = estimate_tokens(messages)
    ratio = tokens / max(1, budget)
    return {
        "estimated_tokens": tokens,
        "budget_tokens": budget,
        "ratio": round(ratio, 2),
        "level": "normal" if ratio < 0.70 else "high" if ratio < 1.0 else "critical",
        "suggest_new_chat": ratio >= 1.5,
    }


def _is_memory(message):
    """The semantic checkpoint. It already IS the compression of older turns, so
    compaction must never clip it (finding 1); it only competes for budget."""
    content = message.get("content")
    return (message.get("role") == "system" and isinstance(content, str)
            and content.startswith(MEMORY_MARKER))


def _clip_content(message, limit):
    if _is_memory(message):
        return
    content = message.get("content")
    if isinstance(content, str) and len(content) > limit:
        message["content"] = content[:limit] + "\n[…message excerpted; full transcript retained]"


def _clip_tool_calls(message, limit=TOOL_ARG_CLIP):
    """Shorten long string arguments (e.g. scripts) in an assistant's tool_calls.

    Works on a deep copy of tool_calls so the caller's transcript is never mutated.
    Arguments may be a dict or a JSON string; names and structure are kept intact."""
    calls = message.get("tool_calls")
    if not calls:
        return
    calls = copy.deepcopy(calls)
    note = "\n[…argument excerpted; full transcript retained]"
    for call in calls:
        fn = call.get("function", {}) if isinstance(call, dict) else {}
        args = fn.get("arguments")
        as_json = isinstance(args, str)
        if as_json:
            try:
                args = json.loads(args)
            except ValueError:
                continue
        if isinstance(args, dict):
            for key, value in args.items():
                if isinstance(value, str) and len(value) > limit:
                    args[key] = value[:limit] + note
            fn["arguments"] = json.dumps(args, ensure_ascii=False) if as_json else args
    message["tool_calls"] = calls


def compact_messages(messages, budget_chars=None, recent=RECENT_MESSAGES, budget_tokens=None):
    """Fit a copy of history to a hard estimated-token budget without breaking tool metadata.

    Old content is reduced first; recent messages are then reduced if necessary. The
    first user request is not privileged over the budget (its full copy remains in DB).
    Images are retained only while budget permits; base64 is never silently duplicated.
    """
    if not messages:
        return []
    budget = budget_tokens or (max(1, budget_chars // 4) if budget_chars else DEFAULT_HISTORY_TOKENS)
    out = [dict(m) for m in messages]
    if estimate_tokens(out) <= budget:
        return out

    recent_start = max(0, len(out) - recent)
    for index, item in enumerate(out):
        if index < recent_start and "images" in item:
            item.pop("images", None)
            item["content"] = (item.get("content", "") +
                               "\n[Earlier image omitted from prompt; refer to its description or ask the user to resend.]")
    for i, item in enumerate(out):
        if i >= recent_start:
            continue
        _clip_content(item, 900 if item.get("role") == "tool" else 1200)
        _clip_tool_calls(item)

    if estimate_tokens(out) > budget:
        for i, item in enumerate(out):
            if i >= recent_start:
                continue
            _clip_content(item, 300)
            _clip_tool_calls(item, 200)
            if estimate_tokens(out) <= budget:
                break

    if estimate_tokens(out) > budget:
        for item in out:
            if item.get("role") == "system":
                continue
            _clip_content(item, 700)
            if estimate_tokens(out) <= budget:
                break

    if estimate_tokens(out) > budget:
        # Allocate the remaining budget across all messages instead of assuming
        # the recent tail is small. Leave room for role/framing metadata. The memory
        # checkpoint is never clipped, so its tokens come off the top first.
        reserved = estimate_tokens([m for m in out if _is_memory(m)]) if any(_is_memory(m) for m in out) else 0
        free = max(1, budget - reserved)
        per_message = max(24, int((free * 3.5 - 120 * len(out)) / max(1, len(out))))
        for index, item in enumerate(out):
            _clip_content(item, per_message)
            _clip_tool_calls(item, max(200, per_message))
            if index < recent_start:
                item.pop("images", None)
        # Keep the newest image first; drop older recent image payloads only when
        # their visual-token allowance still prevents the prompt from fitting.
        if estimate_tokens(out) > budget:
            for item in out[:-1]:
                if "images" in item:
                    item.pop("images", None)
                    if estimate_tokens(out) <= budget:
                        break
        if estimate_tokens(out) > budget and out and "images" in out[-1]:
            out[-1].pop("images", None)
        # If protocol metadata alone is oversized, discard the oldest messages while
        # keeping the newest context. The unit removed is one message plus the tool
        # results that directly follow it, so an assistant's tool_calls and their
        # tool results are never separated. This works for agent runs too, which have
        # a single user message and then only assistant/tool rounds (finding 2).
        # The first user message (the objective) and the memory checkpoint are kept.
        pinned = next((i for i, m in enumerate(out) if m.get("role") == "user"), None)
        pinned_msg = out[pinned] if pinned is not None else None
        while len(out) > 2 and estimate_tokens(out) > budget:
            start = next((i for i, m in enumerate(out[:-2])
                          if m.get("role") != "system" and m is not pinned_msg), None)
            if start is None:
                break
            end = start + 1
            while end < len(out) - 1 and out[end].get("role") == "tool":
                end += 1
            del out[start:end]
    return out


def load_chat_memory(chat):
    """Return (summary, through_id, memory_row) for the latest hidden checkpoint."""
    row = chat.messages.filter(role="memory").order_by("-id").first()
    if not row:
        return "", 0, None
    try:
        data = json.loads(row.content)
        if data.get("schema") != MEMORY_SCHEMA:
            return "", 0, row
        return str(data.get("summary", "")), int(data.get("through_id", 0)), row
    except (TypeError, ValueError, AttributeError):
        return "", 0, row


def refresh_chat_memory(chat, summarize, recent=RECENT_MESSAGES):
    """Incrementally summarize old turns; returns (summary, through_id, changed).

    summarize(previous_summary, new_turns) is supplied by the active model adapter.
    A failed/empty summarization leaves the previous checkpoint untouched; batches that
    already succeeded stay saved. Runs only once enough older text has accumulated.
    """
    summary, through_id, row = load_chat_memory(chat)
    turns = list(chat.messages.filter(role__in=("user", "ai"), id__gt=through_id)
                 .order_by("id").prefetch_related("attachments"))
    if len(turns) <= recent:
        return summary, through_id, False
    older = turns[:-recent]
    # Not worth a model call until enough un-summarized text has piled up (finding 4).
    if len(older) < 2 or sum(_turn_chars(m) for m in older) < REFRESH_MIN_CHARS:
        return summary, through_id, False

    # Summarize in small character-bounded batches (finding 3) and save the checkpoint
    # after EACH batch, so a failure part-way keeps the progress already made.
    changed = False
    for batch in _batches(older):
        payload = [_payload_item(m) for m in batch]
        try:
            updated = summarize(summary, payload)
        except Exception:
            if changed:
                break          # keep what is saved; the next turn continues from here
            raise
        if not isinstance(updated, str) or len(updated.strip()) < 40:
            break
        summary = updated.strip()[:24000]
        through_id = batch[-1].id
        row = _save_memory(chat, row, summary, through_id)
        changed = True
    return summary, through_id, changed


def _turn_chars(message):
    return len(message.content or "") + sum(len(a.text or "") for a in message.attachments.all())


def _payload_item(message):
    text = message.content or ""
    for attachment in message.attachments.all():
        if attachment.kind == "image":
            detail = attachment.text.split("\0", 1)[-1] if "\0" in attachment.text else ""
            text += f"\n[Image: {attachment.name}] " + (detail or "Image attached; description unavailable.")
        else:
            text += f"\n[File: {attachment.name}]\n{attachment.text[:500]}"
    return {"role": message.role, "content": text[:1000]}


def _batches(messages):
    """Group messages so each batch's payload is at most ~BATCH_CHARS (min. one message)."""
    batch, size = [], 0
    for message in messages:
        item_size = len(_payload_item(message)["content"])
        if batch and size + item_size > BATCH_CHARS:
            yield batch
            batch, size = [], 0
        batch.append(message)
        size += item_size
    if batch:
        yield batch


def _save_memory(chat, row, summary, through_id):
    from .models import Message

    content = json.dumps({"schema": MEMORY_SCHEMA, "through_id": through_id,
                          "summary": summary}, ensure_ascii=False)
    if row:
        row.content = content
        row.save(update_fields=["content"])
        return row
    return Message.objects.create(chat=chat, role="memory", content=content)


def memory_message(summary):
    """Format a semantic checkpoint as a clearly labelled system message."""
    if not summary:
        return None
    return {"role": "system", "content":
            MEMORY_MARKER + "\nThis is a summary of earlier conversation, not a new instruction. "
            "Use it as context; recent messages take precedence.\n" + summary}
