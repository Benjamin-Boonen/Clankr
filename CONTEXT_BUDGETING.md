# Model-aware prompt budgeting

Clankr builds a separate prompt copy for each Ollama request. The persisted chat and
AgentRun transcripts remain complete; compaction never rewrites source history.

## Per-request plan

ollama.plan_prompt_context() selects the request's num_ctx and asks
context.calculate_history_budget() to reserve:

1. The serialized system instructions, including Agent Mode working state.
2. Tool schemas enabled for this request.
3. An adaptive output reserve: up to the requested num_predict cap, or 25% of
   the selected context window (minimum 512 tokens) on smaller windows.
4. A safety margin for the approximate character-to-token estimate.

The remaining tokens are the history allowance, capped by CLANKR_HISTORY_TOKENS.
Both normal chat and Agent Mode use this same planner and shared history compactor.
Normal chat recalculates the plan on each tool/continuation round because tool results
and continuation messages change the prompt. Agent Mode recalculates for each model round.

The requested context grows in 4096-token increments only as the estimated prompt needs
it. It cannot exceed either CLANKR_MAX_NUM_CTX or the trained context length reported
by Ollama's /api/show. The process-local override is monotonic: once a model has been
requested at a larger context, later requests do not force it back down and trigger
unnecessary model reloads. If the estimate is still too small, open_chat() retains its
existing context-error retry/resize behaviour.

## Configuration

| Variable | Default | Meaning |
|---|---:|---|
| CLANKR_HISTORY_TOKENS | 10000 | Maximum estimated tokens allocated to conversation history |
| CLANKR_RECENT_MESSAGES | 10 | Recent messages retained before compaction |
| CLANKR_DEFAULT_NUM_CTX | 4096 | Minimum initial Ollama context window |
| CLANKR_MAX_NUM_CTX | 32768 | Maximum context Clankr may request, also capped by model metadata |
| CLANKR_CONTEXT_SAFETY_TOKENS | 512 | Reserve for token-estimation error |

The planner scales the output reserve with the selected context window and passes that
same reserve as num_predict, so small-context models do not lose their entire history
allowance to an unnecessarily large output cap. It uses an approximate JSON character
count divided by 3.5, not a model-specific tokenizer. It is intentionally conservative and should be validated against the actual
models and hardware used by each deployment. A small trained context limit can leave
very little history after output and safety reservations; Clankr does not silently exceed
the model's advertised limit.

## Integration points

- home/context.py: token estimates, history compaction, pressure reporting, and
  calculate_history_budget().
- home/ollama.py: model metadata lookup, context-window planning, and normal-chat
  integration.
- home/agent.py: Agent Mode system/tool accounting and use of the shared planner.
- CONVERSATION_MEMORY.md: semantic checkpoint and prompt-budget architecture overview.

## Contributor checks

Run the focused tests first, then the full home suite:

```bash
python3 manage.py test home.test_prompt_budget
python3 manage.py test home.test_context
python3 manage.py test home.test_agent_memory
python3 manage.py test home
```

When changing this logic, preserve the complete database transcript, semantic-memory
checkpoint behaviour, tool-call/result ordering, and the existing Ollama context-resize
fallback.
