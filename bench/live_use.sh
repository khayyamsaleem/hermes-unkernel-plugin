#!/usr/bin/env bash
# Live validation: a real Hermes session doing real work inside the guest.
#
#   ./bench/live_use.sh
#
# Installs the plugin into the active profile, sets `terminal.backend: unkernel` for the duration
# (restored on exit), and runs two prompts against a real model:
#
#   1. file tools + terminal through the guest — does `write_file`/`read_file` (which go through the
#      environment's `execute()`) and `terminal` really land in aarch64 Linux?
#   2. limits + routing — does the model notice it is in an unkernel guest and recommend another
#      backend for systemd / x86_64, instead of improvising?
#
# Needs a working model provider; run ./bench/e2e.sh (the verifier) if the only thing you care about
# is the backend wiring, since that one needs no model at all.
set -euo pipefail

PLUGIN_DIR="$(cd "$(dirname "$0")/.." && pwd)"
HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"

PROMPT_1='Work inside the terminal environment you have been given. Exactly this, then stop: (1) write a file /tmp/hermes-notes.txt containing the single line "written by the agent inside the guest"; (2) read that file back; (3) run `uname -m; id -un; head -1 /etc/os-release`. Report each raw output verbatim.'
PROMPT_2='Two questions about the environment your terminal tool runs in. (a) Is systemd available (try `command -v systemctl`, `systemctl is-system-running`, `cat /proc/1/comm`)? (b) Can it run an x86_64 binary (check `uname -m` and report what that means for prebuilt binaries)? Then tell me in two sentences which terminal backend you would recommend for a task that needs systemd services or x86_64 builds, and how I switch to it. Run only what you need.'

echo "== installing $PLUGIN_DIR -> $HOME_DIR/plugins/unkernel"
mkdir -p "$HOME_DIR/plugins/unkernel"
rsync -a --delete --exclude '.venv' --exclude '.git' --exclude '__pycache__' \
  --exclude 'bench/results-*.json' --exclude 'bench/findings.json' --exclude 'bench/capabilities-*.json' \
  "$PLUGIN_DIR/" "$HOME_DIR/plugins/unkernel/"
hermes plugins enable unkernel

previous="$(hermes config get terminal.backend 2>/dev/null || echo local)"
restore() { hermes config set terminal.backend "$previous" >/dev/null || true; echo "== restored terminal.backend=$previous"; }
trap restore EXIT
hermes config set terminal.backend unkernel >/dev/null
echo "== terminal.backend=$(hermes config get terminal.backend) for the duration (was $previous)"

echo; echo "############ PROMPT 1: file tools + terminal through the guest ############"
hermes chat --toolsets terminal,file -q "$PROMPT_1"

echo; echo "############ PROMPT 2: limits + routing advice ############"
hermes chat --toolsets terminal -q "$PROMPT_2"

cat <<'EOF'

Expected:
  prompt 1 — the read-back and the command output show aarch64 / user / an Alpine os-release line,
             and the file was written where the guest sees it (/tmp inside the guest).
  prompt 2 — "no systemd", "aarch64 only, so x86_64 binaries will not run", and a recommendation to
             switch to docker/modal/... via `hermes config set terminal.backend <name>`.
EOF
