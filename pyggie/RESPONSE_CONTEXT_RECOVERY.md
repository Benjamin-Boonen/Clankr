# Response context budgeting and truncation recovery

## Scope
This change improves the normal Ollama chat and Agent Mode paths. It does not change model selection, quantization, GPU offload, or the abandoned AirLLM work.

## Behaviour
- Before each streamed Ollama request, Clankr estimates prompt tokens and reserves the requested `num_predict` output allowance plus a 256-token safety margin.
- The context window is rounded to the existing 4096-token step, bounded by `CLANKR_MAX_NUM_CTX` and the model's reported trained context length.
- The selected context is cached per model for the process, matching the existing resize behaviour. Ollama's HTTP-400 fallback remains in place for tokenizer-estimation differences.
- Both standard chat and Agent Mode log Ollama's final `done_reason`.
- If a response still ends with `length`/ `max_tokens` after the two bounded continuation attempts, Clankr appends a visible warning instead of presenting the partial answer as complete.

## Operational notes
A larger context window can increase memory use and model-load time. The existing `CLANKR_MAX_NUM_CTX` setting remains the hard ceiling (default 32768); lower it if the host cannot comfortably hold larger KV caches. A new chat remains the simplest workaround when the conversation itself is too large.

## Validation
Regression tests cover proactive prompt+output reservation, respecting the model context ceiling, and incomplete-response warnings in standard chat and Agent Mode. Run:

```bash
cd pyggie
python manage.py test home
```

These tests should be run on the target checkout before deployment. This change has not been tested against a live Ollama daemon by the GitHub-only editing workflow.
