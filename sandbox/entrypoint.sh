#!/bin/sh
# usage: lcc-run s01   -> runs /course/s01_*/code.py inside /workspace
set -e
ch="$1"
dir=$(ls -d /course/${ch}_*/ 2>/dev/null | head -1)
[ -n "$dir" ] || { echo "unknown chapter: $ch" >&2; exit 2; }
# give the agent a git repo to work in (s13 worktrees need one)
[ -d /workspace/.git ] || { git init -q /workspace && git -C /workspace -c user.email=learner@lcc -c user.name=learner commit -q --allow-empty -m init; }
# some chapters read files relative to the repo (e.g. skills/)
[ -e /workspace/skills ] || ln -s /course/skills /workspace/skills 2>/dev/null || true
exec python "${dir}code.py"
