#!/bin/bash
#
# Required parameters:
# @raycast.schemaVersion 1
# @raycast.title cc:server
# @raycast.mode silent
#
# Optional parameters:
# @raycast.packageName Claude
# @raycast.icon 🖥️
# @raycast.argument1 { "type": "text", "placeholder": "label (empty = main)", "optional": true }
# @raycast.argument2 { "type": "dropdown", "placeholder": "account", "optional": true, "data": [{"title": "auto (pool picks)", "value": ""}, {"title": "claude_all", "value": "claude_all"}, {"title": "claude", "value": "claude"}] }
# @raycast.argument3 { "type": "text", "placeholder": "directory (empty = ~/cc)", "optional": true }
#
# Documentation:
# @raycast.description Open / reattach a persistent Claude session on server (tmux, survives closing the lid, account picked from the pool). Spec: docs/design/cc-open.md in the Gideon repo.
# @raycast.author Gideon

# installed into ~/.raycast-scripts via a symlink: follow the chain back to the repo root
SELF="${BASH_SOURCE[0]}"
[ -L "$SELF" ] && SELF="$(readlink "$SELF")"
ROOT="$(cd "$(dirname "$SELF")/../../.." && pwd)"
exec "$ROOT/bin/gideon-python" "$ROOT/services/cc_open/run.py" open server "${1:-}" "${2:-}" "${3:-}"
