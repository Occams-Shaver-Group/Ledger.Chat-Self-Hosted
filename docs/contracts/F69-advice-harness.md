# CONTRACT F69 — accounting-advice harness (DeepSeek-flash, comprehensive snapshot)

**Status:** approved 2026-12-01. Owner decisions are binding.

## Why the feature exists

The chat's advice answer must handle complex accounting questions in full — for
example: *“Review my chart of accounts and tell me if I have all the correct
accounts required to process monthly fixed asset depreciation transactions.”*
The answer must apply the entity's framework (UK GAAP / IFRS / US GAAP),
jurisdiction, tax system and cash-vs-accrual basis, compare the actual COA,
and give the posting pattern and the policy choices the owner must make.

The current advice path cannot do this: `deepseek-flash` with a 2,048-token
output cap, 12,000-character context, 200-account cap, a generic prompt and
500-character history turns. The model is capable; the harness is not.

## Owner decisions (do not violate)

1. **DeepSeek-flash is the model.** It is a reasoning model and the only
   choice. Do not add a model switch, provider tier, model eval or RAG corpus.
2. **No accounting-policy config screens.** The model must present the viable
   options (depreciation method, useful lives, capitalisation threshold,
   residual value, componentisation) with trade-offs, recommend one for the
   entity's framework/jurisdiction/basis, and ask the owner to choose. It must
   not assume a single policy or demand a settings screen.
3. **Pre-load a comprehensive snapshot** — entity config, tax registrations,
   the full COA with account type, and the conversation history. No tools.
4. **4k–8k-token answer and a 180-second wait are acceptable.**
5. **The model's own accounting knowledge** supplies the standards; no
   standards RAG. Cite the standard from knowledge and flag uncertainty.

## Invariants

1. The advice path uses the existing `LLM_*` endpoint/model (DeepSeek-flash).
   No new provider, model or vault configuration is required.
2. `ADVICE_LLM_MAX_TOKENS` (default **16000** — a reasoning model counts
   hidden reasoning tokens against this, so 16000 leaves room for a 4k–8k
   answer after reasoning), `ADVICE_LLM_TIMEOUT` (default **180.0**),
   `ADVICE_LLM_TEMPERATURE` (default **0.2**),
   `ADVICE_LLM_CONTEXT_CHARS` (default **60000**),
   `ADVICE_LLM_HISTORY_TURN_CHARS` (default **20000**),
   `ADVICE_LLM_HISTORY_TOTAL_CHARS` (default **40000**) are honoured by the
   advice call only. The transaction/JEV paths keep `LLM_MAX_TOKENS=2048`,
   `LLM_TIMEOUT` and temperature 0.
3. `render_context` includes: all entity facts already used, **plus
   `vat_scheme`**, tax registrations, and every COA account's `code`, `name`,
   `category` **and `type`**. It keeps up to **1000** accounts and
   `ADVICE_LLM_CONTEXT_CHARS` characters; it never silently drops the chart
   without saying so.
4. `build_system_prompt` is a senior-accountant brief containing: role,
   entity profile, COA, standards/jurisdiction/basis instructions, the
   **options requirement**, a structured output contract, and guardrails.
   It must explicitly say that no accounting policy is configured and that
   the model must present options and ask the owner to choose.
5. The output contract requires, for a COA/process review: direct answer;
   standards/jurisdiction/basis; a COA gap-analysis table (account, purpose,
   standard, category, suggested code, present/missing); the posting pattern;
   policy options with a recommendation and what the owner must choose; data
   still required; risks/judgment. Long-form markdown is expected.
6. `_with_history` keeps up to `ADVICE_LLM_HISTORY_TURN_CHARS` per turn and
   `ADVICE_LLM_HISTORY_TOTAL_CHARS` total; the UI's `pushChatHistory` keeps
   the same per-turn cap. The prior answer is not truncated to 500 chars.
7. An empty/whitespace LLM answer raises `LLMError`; the route returns 503
   `advice_unavailable`; the UI shows the message. It never renders a blank
   successful answer.
8. The chat-ui LLM-bearing proxy client timeout is **180 seconds** (the API
   advice timeout is 180); the transaction path is unaffected.
9. No new screens, migrations, model providers, RAG, tools or eval suite.
10. `DISABLE_EXTERNAL_EGRESS` behaviour is unchanged: the advice call uses the
    existing LLM endpoint, already covered by the F68 startup guard.

## Files

- `api/src/services/advice_service.py` — settings, context, prompt, history,
  empty-answer guard.
- `api/src/services/orchestrator.py` — `call_llm` gains optional
  `max_tokens`, `timeout`, `temperature` keyword arguments; defaults preserve
  the transaction path exactly.
- `chat-ui/server.py` — `_get_llm_upstream_client` timeout 180.
- `chat-ui/index.html` — `pushChatHistory` per-turn cap 8000.
- `api/tests/unit/test_advice_service.py` — new/updated tests.
- `.env.example`, `docker-compose.yml` — document/pass `ADVICE_LLM_*`.

## Tests (must pass)

- Context includes framework, jurisdiction, accounting basis, account type,
  and more than 200 accounts (e.g. 250).
- Prompt contains the options requirement, the gap-analysis table, the
  standards instruction and the no-policy sentence.
- `call_llm` for advice sends `max_tokens=6000`, `timeout=180`,
  `temperature=0.2`; the transaction path still sends 2048/0.
- Empty answer raises `LLMError`; route maps it to 503.
- History keeps an 8,000-char prior answer (not 500).
- Existing advice/triage/chat-gate tests pass.

## Non-goals

No model/provider change; no policy config table or UI; no standards corpus;
no eval suite; no report/VAT query types (follow-up F71); no deployment in
this contract (the parent deploys to the sandbox after verification).
