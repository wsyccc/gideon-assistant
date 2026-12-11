+++
id = "toolloop"
title = "Tool-loop guards (loops / text-form calls / fallback text)"
summary = "Same tool with same args in two consecutive rounds is not executed again; text-form tool calls in the final round are parsed once; fallback says what was and wasn't found."
expert = "gideon"
paths = ["src/gideon/gateway/toolloop.py"]
design = ["docs/design/gateway.md"]
tests = ["tests/test_gateway.py"]
+++
- `call_key`: (tool name, normalized args) detects loops; when `agent.handle` sees the same key in two consecutive rounds, the second returns `repeat` without executing, and the next round drops tools and adds `ANSWER_NOW` to demand a plain answer. Each round's tools + argument summary go to the `gideon.agent` log.
- `parse_text_calls`: if the model still emits Qwen XML / JSON call text in the tool-less final round, parse it into standard tool_calls, execute once, then finish; fall back only if unparseable.
- `partial_text`: fallback (`max_rounds` / `tool_leak`) says "I checked X but haven't found Y" -- never "please ask again later".
