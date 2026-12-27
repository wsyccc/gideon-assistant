# Quickstart: run Gideon at your place

Gideon was built for one house with several machines. You do not need any of them to run it. You need macOS or Linux, `git`,
[pyenv](https://github.com/pyenv/pyenv) (it installs the pinned Python 3.15) and an internet connection for the first install.

## 1. Install

```bash
git clone https://github.com/wsyccc/gideon-assistant && cd gideon-assistant
bin/bootstrap --standalone
```

This creates `.venv` in the checkout and `~/.config/gideon`. It installs nothing system-wide and starts nothing.

## 2. Try it on a pretend home

```bash
bin/gideon demo
```

A small pretend Home Assistant starts on 127.0.0.1, real capability calls go through the real executor, and everything is
removed at the end. You see a read, a write that is read back, the same request repeated without a second effect, a value that
is refused, and a stranger who is refused. `bin/gideon demo --serve` keeps the house running and prints commands to try.

## 3. Your own Home Assistant

1. In Home Assistant open your profile, *Security*, *Long-lived access tokens*, and create one.
2. Save it to a file only you can read: `umask 077; cat > ~/.config/gideon/ha.token` (paste, Enter, Ctrl-D).
3. Tell Gideon:

```bash
bin/gideon setup --name Jo --ha-url http://homeassistant.local:8123 --ha-token-file ~/.config/gideon/ha.token
```

It tries the connection first and lists thermostats and curtains it found. Choose the ones Gideon may control by running it
again with `--climate climate.… --cover cover.… --replace`. Then:

```bash
bin/gideon run ha.find_entities query=temperature
bin/gideon run ha.climate_set temp_c=21 --request-id evening-1
bin/gideon receipts
```

A write needs a `--request-id` of your choice. Repeating a request with the same id returns the stored receipt; it never acts twice.

## 4. Ask in plain words

`bin/gideon ask "…"` needs a model. Any server with an OpenAI-compatible interface and tool calling works, for example
[Ollama](https://ollama.com):

```bash
bin/gideon setup --model-url http://127.0.0.1:11434/v1 --model qwen3:8b
bin/gideon ask "how warm is the bedroom?"
```

Small models choose the wrong tool more often. The executor still applies the same checks to whatever the model asks for. Answers
are in Chinese by default, because the author's family speaks Chinese.

For queueing, thinking levels and metrics use [local-llm](https://github.com/wsyccc/local-llm) instead: write
`base_url` and `api_key_file` to `~/.config/gideon/gateway.toml` as described in `src/gideon/gateway/llm.py`.

## What works for you, and what does not

| Works on one machine | Needs the author's kind of setup |
| --- | --- |
| executor, receipts, `ha.*` reads, `ha.climate_set`, `ha.cover_set`, `ask`, the test suite | NAS, calendar, phone, school, deals and chat-bot services: they use ssh hosts and secrets registered in `config/machines.toml`, `config/services.toml` and the secret store |

Cloud model sessions (Claude Code, Codex, agy) and the development dispatcher ask an account pool service which account to use
(`src/gideon/agents/poolclient.py`). `bin/gideon ask` with your own model server does not need it.

The service is part of `model-accounts`, which `bin/gideon-venv ensure` installs. Create its registry, `.env` and key file as in
[Run it as a service](https://github.com/wsyccc/model-accounts#run-it-as-a-service), then start it from this checkout:

```bash
.venv/bin/model-accounts mcp serve --http --bind 127.0.0.1 --port 8765 --key-file ~/.model-accounts/mcp.key
```

Tell Gideon where it is:

```bash
export GIDEON_POOL_MCP_URL=http://127.0.0.1:8765/mcp
export GIDEON_POOL_MCP_KEY_FILE=~/.model-accounts/mcp.key
```

Connecting and listing accounts was tried this way. The development dispatcher also expects the machines in
`config/machines.toml`, so adapt that file before using it.

The second group is code to read or adapt. Such a capability says which machine it wants and does nothing else.

## Files

| File | Holds |
| --- | --- |
| `~/.config/gideon/site.toml` | who you are, Home Assistant address, token file name, entities (`src/gideon/site.py`) |
| `~/.config/gideon/gateway.toml` | model server |
| `~/.local/state/gideon/` | receipts and logs |

To remove everything, delete these and the checkout.
