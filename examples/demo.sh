#!/bin/sh
# Runs one reviewed task against the real Grok API and saves the task file to
# examples/sample-run.md. Uses XAI_API_KEY if set, otherwise asks for it
# without echoing. Typical cost: a few cents.
set -eu
export TZ=UTC
cd "$(dirname "$0")/.."
if [ -z "${XAI_API_KEY:-}" ]; then
  printf 'Grok API key (input hidden): '
  stty -echo; read -r XAI_API_KEY; stty echo; printf '\n'
  export XAI_API_KEY
fi
root=$(mktemp -d)
python3 -m grok_relay --root "$root" init >/dev/null
python3 -m grok_relay --root "$root" add "Should I move my side project's CI from GitHub Actions to a self-hosted runner? It runs about 40 builds a month and the repo is public."
python3 -m grok_relay --root "$root" run
id=$(ls "$root/.grok-relay/tasks" | sed -n 's/\.md$//p' | head -1)
python3 -m grok_relay --root "$root" show "$id" > examples/sample-run.md
python3 -m grok_relay --root "$root" spend
echo "Saved examples/sample-run.md"
rm -rf "$root"
