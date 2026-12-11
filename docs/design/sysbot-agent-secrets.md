# System-bot investigation agent: readable dirs and secret denies

> Parent: `sysbot-agent.md`. Code: `services/feishu_bot/sysagent.py` `secret_files` / `content_secret` / `CONTENT_RES`; tests: `test_sysagent.py` (the `secret*` / `content*` cases).

## Rule

Secrets (`secret_files`): every readable dir is scanned recursively (.git/objects skipped; .venv / node_modules / caches are not scanned and denied whole; symlinks are denied too: the Claude tier denies by path, the Codex tier omits links, since resolving would deny the whole link target and targets outside readable roots are unreachable in the sandbox anyway). Files / dirs whose names look secret (`SECRET_RE`: pin / token / secret / passw / cookie / cred / auth / api_key / .env* / env.* / *_env* / envrc / .key / .pem / .p12 / .pfx / .jks / .ppk / .gpg / .kdbx / .ovpn / .netrc / .npmrc / .pgpass / id_rsa|dsa|ecdsa|ed25519 / private) go to `deny_paths` one by one (err on the wide side). **Contents** are scanned too (logs / JSON have ordinary names but may carry tokens, and the agent reads raw files without `scrub_for_cloud`): `CONTENT_RES` matches private-key blocks, sk- / ghp_ / xox / AKIA / AIza / rt. prefixes, JWTs, Bearer headers, user:pass@ in URLs, alphanumeric values ≥12 chars after keys like password / token / api_key (code like `token = os.environ[...]` does not match), and values after password / passwd / secret that are ≥6 chars in quotes or ≥8 chars in a tight `key=value` (no digit required; `getpass()`, `f(password=pw)` do not match). A hit denies that file. Unreadable files and files over `CONTENT_MAX` (64MB) are denied outright; a root whose contents exceed `CONTENT_BUDGET` (2GB) is refused whole. Each chunk is prefiltered by anchor literals before the regexes run; results are cached in the long-running process by (path, size, mtime, ctime, inode) (first full scan on the server ≈30 s, afterwards only changed files). ⚠ Secrets written between the scan and the agent's read are not caught (TOCTOU, open item). `venv` / `site-packages` count as dependency dirs. The repo `.git` history is readable (the repo is on GitHub anyway; no secrets in the repo). A dir with more than `SCAN_CAP` entries cannot be scanned fully → the whole root is refused (fail closed).

## Why scan contents

The agent reads raw files without `scrub_for_cloud`, so name-based denies alone miss a `token=…` inside `run.log`. Measured on the server: 39 readable roots, first scan 32.6 s, cached 1.0 s, 289 denies (content hits included a charger state file, a receipts DB, and 4 pm2 logs).
Performance: one combined regex (case-insensitive + lookaheads) took 7 s per 4MB on Python `re`; splitting into "anchor-literal prefilter + one regex per class" brought a full scan to ≈30 s.

## Known gap

- Secrets appended between scan and read (active logs) are not caught (open item).

## Off-the-shelf options

- Candidates: gitleaks / trufflehog / detect-secrets. Actively maintained, MIT / AGPL / Apache; they run locally without network.
- Decision: in-house. The need is "a deny list over a few hundred MB of logs before each investigation", cached incrementally by (size, mtime, ctime, inode) in the resident bot process. External scanners need subprocesses and have large rule sets (false positives would remove logs the investigation needs); a small set of high-confidence regexes locked by tests is easier to control.

## Source of truth

The files themselves (scanned before each investigation; cache reused only when size, mtime, ctime and inode are all unchanged). The deny list is never written to disk.

## Facts that change

No inference: new logs / state files are covered by rescanning each time; a new key prefix must be added to `CONTENT_RES` with a test.

## Agent fallback

None: all criteria are code (regex + fail closed); scanning never calls a model.

## What may change / failure modes

- A readable root grows past `CONTENT_BUDGET` → refused whole; the investigation loses some evidence (no leak). Check the `keep` returned by `secret_files`.
- False positive (a normal log denied) → the investigation cannot read it; narrow the regex using the non-match samples in the tests, ⛔ do not add an allowlist bypass.
