# Compression audit (Claude, 2026-12-02)

**Verdict:** the compaction *works as designed* on short/medium chats, but it fails in five specific, reproducible
ways that explain hitting the context limit too often. **Status: findings 1-5 fixed on 2026-12-02** (see `CONTEXT_COMPRESSION.md` for the new behaviour; tests in
`test_context.py` and `test_memory.py`). After the fixes the sims show: memory intact (E1), agent prompts under
budget (E2: 7.4k and 9.9k tokens), 13 summarizer requests instead of 54 (E4), backlog summarized (E5). Not fixed:
the budget is still not tied to `num_ctx` / fixed overhead. Not tested against a live model.
The table below is the original (pre-fix) evidence.

## How it was tested
Fake Ollama (no real model), real `context.py` / `ollama.py` / `agent.py` code, Django test DB.
Run from `pyggie/`:
```bash
python ../scripts/sim_compression.py   # E1-E4
python ../scripts/sim_backlog.py       # E5
```
Existing tests (`home.test_context`, `home.test_ctx_resize`: 12 tests) pass, but **no test covers
`refresh_chat_memory` or `summarize_history`.**

## Findings (most impactful first)

| # | Problem | Evidence | Fix |
|---|---------|----------|-----|
| 1 | **Compaction clips the semantic memory.** `compact_messages` treats the memory system message as an "old" message and clips it to 1200 chars (then less). | 6000-char memory + 10 recent msgs of 3000 chars: memory 6000c -> **1247c**; at 5000c each -> **347c**. | Exempt messages starting with `MEMORY_MARKER` from `_clip_content`; subtract their tokens from the budget before clipping the rest. |
| 2 | **Agent mode cannot shrink.** Only `content` is clipped; `tool_calls[].function.arguments` (scripts the agent wrote) never are, and the "drop old exchange" loop needs a later `user` message (an agent run has one, at the start). | 30 rounds x 2000-char scripts: 54.8k -> **23.7k tokens** (budget 10k); 60 rounds: **63.8k**. Past `CLANKR_MAX_NUM_CTX` (32k) -> `ContextTooLarge`. | Clip long string args in old tool calls; drop whole old `assistant(tool_calls)+tool` groups, not "up to next user". Agent has no semantic memory at all. |
| 3 | **Summarizer bypasses `open_chat`.** `summarize_history` posts directly with no `num_ctx`, so Ollama's 4096 default applies. | Chat with 40 old exchanges and no checkpoint: summarizer prompt **6,435 tokens** -> HTTP 400, **every turn, forever**; falls back to clipping (finding 1). | Send `num_ctx` (`_ctx_overrides`) or route through `open_chat`; size batches by characters (~8k), not "30 messages". |
| 4 | **Summarizes on every turn.** Trigger is "more than 10 un-summarized messages", not token pressure, and each call folds in only 2 messages. | 60-turn sim: **54 summarizer calls**, each up to 1800 output tokens, before the reply streams. | Trigger only when the un-summarized tail passes ~60% of the budget (`context_pressure`), then fold in bulk. |
| 5 | **Truncated summaries are stored silently.** Prompt asks for "1,500-3,000 words"; `num_predict` is 1800 tokens (~1,350 words). `done_reason` is never checked. | Sim model that obeys the prompt: **54/54 truncated**, memory ends mid-text (the "next step" is what gets lost). Real-model behaviour not measured. | Ask for <= ~1,000 words; reject/retry a result with `done_reason == "length"`. |

Also: the 10k-token history budget ignores ~825t system prompt + ~1.3k tool schemas (chat) / ~1.9k (agent) + the
4096-token reply reserve, so a "within budget" prompt needs ~16k context. `open_chat` rescues this by reloading
the model larger (the status messages you see), but the budget is not tied to the real `num_ctx`.
Suggested: `history_budget = num_ctx - fixed_overhead - num_predict`.

## Caveats
- Token counts are `chars / 3.5`; no real tokenizer. Maths/LaTeX/code tokenize denser, so real prompts are larger.
- Ollama's behaviour on `num_ctx` mismatch (400 vs silent truncation, reload when options differ) depends on version;
  findings 3-4 assume the 400 documented in `CONTEXT_AUTO_RESIZE.md`.
- Not run against a live model.

## Notes for other agents
- Files: `pyggie/home/context.py` (compaction + memory), `ollama.py` (`summarize_history`, `open_chat`),
  `agent.py` (`_compact_messages`, `_model_round`), `views.py` (`_prepare_history`).
- `CONTEXT_COMPRESSION.md` is out of date: it describes extractive clipping with a 24k-char budget; the code now has a
  semantic checkpoint (hidden `Message(role="memory")`) and a 10k-token budget.
- When fixing, add tests for `refresh_chat_memory` (fake `summarize`) and for agent transcripts with large tool-call args.
