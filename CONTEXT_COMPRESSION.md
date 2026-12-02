# Context compression and long-chat guidance (current behaviour, 2026-12-02)

Two layers keep the prompt inside a token budget. The database transcript is never rewritten; only the
prompt sent to Ollama is reduced. Findings and evidence: `COMPRESSION_AUDIT.md`.

## Layer 1: semantic memory (plain chat only)
- A hidden `Message(role="memory")` row holds an incremental summary (`context.load_chat_memory`).
- `context.refresh_chat_memory` runs before each reply (`views._prepare_history`) but does work only when the
  un-summarized turns older than the last `CLANKR_RECENT_MESSAGES` (10) hold at least
  `CLANKR_MEMORY_REFRESH_CHARS` characters (default 14,000 = 40% of the history budget).
- Older turns are summarized in batches of at most `CLANKR_MEMORY_BATCH_CHARS` (8,000) characters; the checkpoint is
  saved after each batch, so a failure keeps earlier progress. A first-batch failure raises (status "memory update skipped").
- `ollama.summarize_history` sends a `num_ctx` that fits prompt + reply (reusing the size learned in `_ctx_overrides`),
  asks for under 900 words (`SUMMARY_WORDS`), retries once at half that if the reply hit the output cap
  (`done_reason == "length"`), and otherwise trims to the last complete line. It never stores a mid-sentence cut.

## Layer 2: compaction (`context.compact_messages`, chat and agent)
- Budget: `CLANKR_HISTORY_TOKENS` (default 10,000), estimated as characters / 3.5. Not a tokenizer.
- Order: drop old images, clip old message text, clip old tool-call string arguments, then spread the remaining
  budget over all messages, then delete the oldest messages.
- The memory checkpoint is never clipped (it only uses up budget). The first user message (the objective) is never deleted.
- Deletion removes one message plus the tool results directly after it, so a tool call and its results stay paired.
  This also works for agent runs (one user message, then only assistant/tool rounds).
- Input is never mutated (tool_calls are deep-copied before clipping).

## Known limits / not done
- The history budget is not tied to the real `num_ctx` and ignores the system prompt, tool schemas and reply reserve
  (~16k context needed in the worst case). `ollama.open_chat` grows `num_ctx` on demand (`CONTEXT_AUTO_RESIZE.md`).
- Agent mode has no semantic memory; it relies on layer 2 only.
- Token counts are estimates; no live model test has been run (fake Ollama only).

## Tests and simulations
```bash
cd pyggie && python manage.py test home
python ../scripts/sim_compression.py   # E1-E4
python ../scripts/sim_backlog.py       # E5
```
Rules for other agents: keep compaction non-mutating; test tool calls together with their results; do not claim
exact token counts unless a model-compatible tokenizer is integrated.
