#!/bin/sh
# usage: scripts/run-chapter.sh s01 [session_id]
# Starts an interactive, network-isolated sandbox running that chapter's code.py.
set -e
cd "$(dirname "$0")/.."
ch="${1:?chapter, e.g. s01}"
sid="${2:-dev-$ch-$(date +%H%M%S)}"
ws="$PWD/workspaces/$sid"
mkdir -p "$ws"
echo "session: $sid   workspace: $ws"
echo "watch:   python dev/watch_events.py $sid --token \$EVENTS_TOKEN"
exec docker compose --profile sandbox run --rm \
  -e ANTHROPIC_BASE_URL="http://gateway:8080/s/$sid" \
  -e ANTHROPIC_API_KEY=dummy \
  -e MODEL_ID=sandbox-model \
  -v "$ws:/workspace" \
  sandbox "$ch"
