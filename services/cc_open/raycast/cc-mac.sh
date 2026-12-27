#!/bin/bash
#
# Required parameters:
# @raycast.schemaVersion 1
# @raycast.title cc:mac
# @raycast.mode silent
#
# Optional parameters:
# @raycast.packageName Claude
# @raycast.icon 💻
# @raycast.argument1 { "type": "text", "placeholder": "Label (empty = main)", "optional": true }
# @raycast.argument2 { "type": "dropdown", "placeholder": "Account", "optional": true, "data": [{"title": "Auto (pool picks)", "value": ""}, {"title": "claude_all", "value": "claude_all"}, {"title": "claude", "value": "claude"}] }
# @raycast.argument3 { "type": "text", "placeholder": "Directory (empty = ~/cc)", "optional": true }
#
# Documentation:
# @raycast.description Open / reattach a Claude session on this MacBook (account picked by the pool). Doc: Gideon repo docs/design/cc-open.md.
# @raycast.author Gideon

# Installed into ~/.raycast-scripts via symlink: follow the chain to find the repo root
SELF="${BASH_SOURCE[0]}"
[ -L "$SELF" ] && SELF="$(readlink "$SELF")"
ROOT="$(cd "$(dirname "$SELF")/../../.." && pwd)"
exec "$ROOT/bin/gideon-python" "$ROOT/services/cc_open/run.py" open mac "${1:-}" "${2:-}" "${3:-}"
