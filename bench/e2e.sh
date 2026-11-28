#!/usr/bin/env bash
# End-to-end check: prove this backend works *through Hermes*, not just on its own.
#
#   ./bench/e2e.sh          # canonical: registry -> factory -> real guest (no LLM needed)
#   ./bench/e2e.sh --chat   # extra: one real agent turn (needs a working model provider)
#
# The default runs tests/verify_backend.py with Hermes' own interpreter: it registers the provider in
# `agent.terminal_env_registry`, builds the environment through
# `tools.terminal_tool_backends._create_environment` — the exact factory the terminal tool calls —
# and then runs a command in a real guest.
#
# Why --chat is not the default: it needs the profile's model provider (a local bridge here, served
# on a per-launch port, so a copied home goes stale), and `TERMINAL_ENV=unkernel` on its own selects
# nothing — config.yaml's `terminal.backend` wins over the env var, so an env-var-only test silently
# measures the HOST: it reports `arm64` and your username instead of `aarch64` and `user`.
set -euo pipefail

PLUGIN_DIR="$(cd "$(dirname "$0")/.." && pwd)"
HERMES_PY="$(ls -d "$HOME"/.hermes/installs/*/environments/*/venv/bin/python3 2>/dev/null | head -1 || true)"
: "${HERMES_PY:=python3}"

if [ "${1:-}" = "--chat" ]; then
  echo "== in-place agent turn: terminal.backend=unkernel for the duration (restored on exit)"
  HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
  mkdir -p "$HOME_DIR/plugins/unkernel"
  rsync -a --delete --exclude '.venv' --exclude '.git' --exclude '__pycache__' \
    --exclude 'bench/results-*.json' --exclude 'bench/findings.json' \
    "$PLUGIN_DIR/" "$HOME_DIR/plugins/unkernel/"
  hermes plugins enable unkernel
  previous="$(hermes config get terminal.backend 2>/dev/null || echo local)"
  trap 'hermes config set terminal.backend "$previous" >/dev/null || true' EXIT
  hermes config set terminal.backend unkernel >/dev/null
  hermes plugins doctor unkernel
  hermes chat --toolsets terminal -q 'Use the terminal tool exactly once to run `uname -m; id -un; head -1 /etc/os-release` and report its raw output verbatim.'
  echo
  echo "Expected: aarch64 / user / an Alpine or Debian os-release line. 'arm64' plus your own"
  echo "username means the command ran on the host: the backend was not selected."
  exit 0
fi

echo "== interpreter: $HERMES_PY"
echo "== HERMES_AGENT_REPO: ${HERMES_AGENT_REPO:-$HOME/.hermes/hermes-agent}"
HERMES_AGENT_REPO="${HERMES_AGENT_REPO:-$HOME/.hermes/hermes-agent}" "$HERMES_PY" "$PLUGIN_DIR/tests/verify_backend.py"
