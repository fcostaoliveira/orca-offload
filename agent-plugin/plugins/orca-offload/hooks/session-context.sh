#!/bin/sh
# Prints what a starting agent should know about an Offload handoff of this
# workspace, or nothing. Never fails: a hook must not stop a session starting.
helper="$HOME/.local/bin/orca-offload"
[ -x "$helper" ] || helper=$(command -v orca-offload 2>/dev/null) || exit 0
"$helper" session-context "$@" 2>/dev/null
exit 0
