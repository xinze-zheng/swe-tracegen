# Keeping past reasoning in every prompt

Many chat templates keep only the latest turn's reasoning. In a multi-turn agent loop that means the teacher cannot
see what it thought before, and the traces lose that history. The setting flag is rarely the problem. The usual cause
is a client that drops the reasoning field from the message history without any error.

## The five places that keep it

1. **Template.**
   - The server renders Qwen4 with `encoding_qwen4.py`, where `preserve_thinking` defaults to true.
   - The driver also sends `chat_template_kwargs = {"preserve_thinking": true, "reasoning_effort": "high"}` on every
     call (`MODEL_KWARGS` in `ops/driver.py`), so a changed default cannot silently switch it off.
2. **Server output.** `--reasoning-parser qwen4` returns the reasoning as `reasoning_content`, separate from `content`
   and `tool_calls`.
3. **Client.**
   - mini-swe-agent 2.4.6's LitellmModel stores each assistant message as `message.model_dump()`, with
     `reasoning_content`, and strips only `extra` before the next call. LiteLLM's `hosted_vllm` provider forwards the
     field.
   - Qwen4 reads `reasoning_content` or `reasoning`; Qwen3.8 reads only `reasoning_content`.
   - `keep_empty_reasoning=False`: turns without reasoning are not padded with an empty field. Qwen4 skips reasoning
     on about a third of turns at effort high.
4. **Routing.** `X-Session-ID` (the trial name) pins a rollout to one engine, so its growing prefix, reasoning
   included, stays in that engine's prefix cache.
5. **Checks.**
   - Before a run, `ops/smoke_roundtrip_router.py`: a reply must come back with reasoning, mini-swe-agent must send it
     back, and the next prompt must be longer with it than without it, given the same tool replies.
   - After a run, `ops/replay_check.py <job dir> [n]`: it rebuilds a late turn's exact request from the stored
     messages (as mini-swe-agent sends it) and counts its tokens with a 1-token probe. The count must equal the
     `prompt_tokens` vLLM recorded for that turn. With past reasoning removed, the count is 15-55% lower.
   - `ops/trace_checks.py` also reports per-turn prompt growth against the previous completion. That check is weak,
     because tool output dominates the growth.

Re-run both checks whenever any of these changes: the client, the vLLM build or frontend, or the teacher.

## Downstream (SFT)

Render training rows with the past reasoning kept as well. For Granite, that means `truncate_history_thinking=False`:
its default strips all earlier reasoning as soon as a user message follows, for example mini-swe-agent's format-error
warning. Serve the trained model the same way.
