#!/usr/bin/env bash
# End-to-end check: route a real Hermes session's terminal tool through this plugin.
#
#   ./bench/e2e.sh              # contained: a scratch HERMES_HOME under $TMPDIR (default)
#   ./bench/e2e.sh --in-place   # install into the live profile and use it there (mutates config)
#
# Why contained by default: config.yaml's `terminal.backend` wins over the TERMINAL_ENV env var
# (tools/terminal_scope.py projects: defaults <- .env TERMINAL_* <- env_overlay <- config.yaml), so
# an env-var-only test silently runs on the HOST — which is how the first version of this script
# "passed" while measuring nothing: it reported the host's `arm64` and username. The scratch home
# sets the backend in YAML instead, and never touches the live profile.
# The backend also needs `plugins.isolation: in_process` (Hermes' default).
set -euo pipefail

PLUGIN_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PROMPT='Use the terminal tool exactly once to run `uname -m; id -un; head -2 /etc/os-release` and then report its raw output verbatim. Do not run anything else.'
IN_PLACE=0
[ "${1:-}" = "--in-place" ] && IN_PLACE=1

install_plugin() {  # install_plugin <hermes-home>
  local dest="$1/plugins/unkernel"
  mkdir -p "$dest"
  rsync -a --delete \
    --exclude '.venv' --exclude '.git' --exclude '__pycache__' \
    --exclude 'bench/results-*.json' --exclude 'bench/findings.json' \
    "$PLUGIN_DIR/" "$dest/"
}

if [ "$IN_PLACE" = "1" ]; then
  HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
  echo "== in-place: installing into $HOME_DIR (this changes your terminal backend)"
  install_plugin "$HOME_DIR"
  hermes plugins enable unkernel
  previous="$(hermes config get terminal.backend 2>/dev/null || echo local)"
  restore() { hermes config set terminal.backend "$previous" >/dev/null || true; }
  trap restore EXIT
  hermes config set terminal.backend unkernel >/dev/null
  echo "== terminal.backend: $(hermes config get terminal.backend) (restored to $previous at exit)"
else
  HOME_DIR="$(mktemp -d "${TMPDIR:-/tmp}/hermes-unkernel-e2e.XXXXXX")"
  echo "== scratch HERMES_HOME: $HOME_DIR"
  for f in config.yaml .env auth.json; do
    [ -f "$HOME/.hermes/$f" ] && cp "$HOME/.hermes/$f" "$HOME_DIR/$f" || true
  done
  install_plugin "$HOME_DIR"
  HERMES_HOME="$HOME_DIR" hermes plugins enable unkernel >/dev/null
  HERMES_HOME="$HOME_DIR" hermes config set plugins.isolation in_process >/dev/null
  HERMES_HOME="$HOME_DIR" hermes config set terminal.backend unkernel >/dev/null
  echo "== terminal.backend in the scratch home: $(HERMES_HOME="$HOME_DIR" hermes config get terminal.backend)"
  trap 'rm -rf "$HOME_DIR"' EXIT
fi

echo "== doctor"
HERMES_HOME="$HOME_DIR" hermes plugins doctor unkernel

echo "== one real agent turn"
HERMES_HOME="$HOME_DIR" hermes chat --toolsets terminal -q "$PROMPT"

cat <<'EOF'

Expected: the guest's own answers — `aarch64`, `user`, and an Alpine or Debian /etc/os-release line.
The failure this catches: `arm64` (Apple silicon) plus your host user name means the command ran on
the host, i.e. the backend was not selected at all.
EOF
