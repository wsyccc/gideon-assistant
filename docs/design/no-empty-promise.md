# No empty "I'll do it later" promises

> Code `src/gideon/gateway/promise.py` (pure functions), exit `Turn.say` in `services/feishu_bot/turn.py`; tests `tests/test_promise.py`, `services/feishu_bot/test_promise_guard.py`. Follows `writeretry.md` (queued retry).

## Problem and approach

A calendar read timed out and Elsa answered that she would create the entry once the data source recovered and there was no need to repeat it, though nothing in the system would ever do it. All criteria are in code, ⛔ no relying on a prompt:

- **Promise**: a time word (「稍后 / 等会儿 / 缓过来 / 恢复后」 later / once it recovers) + 「我 / 就 / 会 / 帮你」 (I / will / for you) + an action verb (建 / 写 / 补 / 查 / 通知… create / write / redo / check / notify) in one sentence, or 「我会补上 / 不用你再说一遍」 (I'll add it / no need to say it again). Asking the user to come back later (「你可以稍后再叫我一次」) doesn't count.
- **Queued task**: a call result this turn with `status=unknown` and `pending=True` (failed before writing and queued for retry, or read-back pending and queued for recheck; both report to the original thread); `agent.handle` records the request id in `calls[].task`.
- **Promise without a queued task** → remove the promise clause (and what follows in the sentence), add 「这次没写上,你可以稍后再叫我一次」 (not written, ask me again later; non-write promises: 「这次没办成…」).
- **With a queued task** → the reply says 「已排队,会在原话题告诉你结果」 (queued, result in this thread; not repeated if the model said so). Idempotent.
- Only newly generated replies (`say(fresh=True)`); confirm cards / verbatim replies skip it. Hard-coded reply texts don't promise either (`BYPASS_NO_LIVE` asks the user to ask again).

## Off-the-shelf evaluation

Candidate: tell the model in the prompt not to promise (unreliable, the model made the promise itself). Decision: own — judged by code at the exit, same layer as the `leaks_tool_call` gate; no library exists.

## Truth / derivation / agent fallback / changes

- Truth: `pending` and the request id in call results (executor receipts), not the model's words.
- Derivation: the promise word list is a regex and can miss or misfire; a wrong removal hurts more than a miss, so add examples to the "is / isn't a promise" sets in `tests/test_promise.py` before changing the regex.
- Agent fallback: no model judges; worst case one sentence is removed and the user is told to say it again.
- Changes: a new queuing capability is recognized automatically as long as it returns `unknown + pending`.
