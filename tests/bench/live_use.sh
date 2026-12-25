#!/usr/bin/env bash
# Live end-to-end check: real Hermes sessions, a real model, the plugin as Hermes installs it.
#
#   ./tests/bench/live_use.sh                      # needs a working model provider in the active profile
#   UNKERNEL_TOOLS_DIR=/path ./tests/bench/live_use.sh   # also checks execute_code with a guest python3
#
# Everything happens in a throwaway Hermes home outside ~/.hermes/profiles, seeded from a clone of
# the active profile (`hermes profile create --clone`: config, keys and skills; messaging channels
# stay behind; the clone itself is deleted at once). The profile you use is never touched.
#
# Why not just a profile: `hermes chat` runs its turns in the gateway that serves the home, and a
# multiplexed gateway (the Desktop app's) serves every profile under ~/.hermes/profiles with the
# plugins it loaded at startup. A new profile's sessions would then run your default profile's copy
# of this plugin, whatever version that is. A home outside profiles/ gets a gateway of its own,
# started for these runs (sessions only: no messaging platforms) and stopped on exit.
#
# Each prompt is checked for what only the guest would print (aarch64, uid `user`, Debian), so a run
# that silently fell back to the host cannot pass: the host is arm64 and runs as you.
set -uo pipefail

PLUGIN_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
SEED="unkernelseed$$"
WORK="$(cd "$(mktemp -d)" && pwd -P)"   # resolved: Hermes records /private/var, not /var
chmod 700 "$WORK"
export HERMES_HOME="$WORK/home"
FAILED=0

stop_own_gateway() {  # only the gateway whose pid file says it serves this home
  local pidfile="$HERMES_HOME/gateway.pid" pid
  [ -f "$pidfile" ] || return 0
  pid="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d["pid"] if d.get("hermes_home")==sys.argv[2] else "")' "$pidfile" "$HERMES_HOME" 2>/dev/null)"
  [ -n "$pid" ] && kill "$pid" 2>/dev/null || return 0
  for _ in $(seq 60); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
  echo "== stopped the e2e gateway (pid $pid)"
}

cleanup() {
  stop_own_gateway
  for pid in $(pgrep -f "$HERMES_HOME/plugins/unkernel/unkernel_backend/host.mjs" 2>/dev/null); do kill "$pid" 2>/dev/null; done
  rm -rf "$WORK"
  echo "== removed the e2e home"
}
trap cleanup EXIT

h() { hermes "$@"; }

check() {  # check <label> <file> <extended regex>...
  local label="$1" file="$2"; shift 2
  local missing=()
  for pattern in "$@"; do grep -Eqi -- "$pattern" "$file" || missing+=("$pattern"); done
  if [ ${#missing[@]} -eq 0 ]; then echo "PASS  $label"; else echo "FAIL  $label (missing: ${missing[*]})"; FAILED=1; fi
}

ask() {  # ask <name> <toolsets> <prompt> [extra hermes chat args...]
  local name="$1" toolsets="$2" prompt="$3"; shift 3
  echo; echo "############ $name ############"
  local started=$SECONDS
  h chat -Q --toolsets "$toolsets" --max-turns 12 "$@" -q "$prompt" 2>&1 | tee "$WORK/$name.out"
  echo "(${name}: $((SECONDS - started)) s)"
}

echo "== seeding $HERMES_HOME from a clone of the active profile"
( unset HERMES_HOME
  hermes profile create "$SEED" --clone --no-alias >/dev/null
  seed_dir="$(hermes profile show "$SEED" | awk '/^Path:/ {print $2}')"
  mkdir -p "$WORK/home"
  for f in config.yaml .env SOUL.md; do [ -e "$seed_dir/$f" ] && cp -p "$seed_dir/$f" "$WORK/home/"; done
  hermes profile delete "$SEED" -y >/dev/null )
HOME_DIR="$HERMES_HOME"
[ -f "$HOME_DIR/config.yaml" ] || { echo "seeding failed"; exit 1; }

echo "== installing $PLUGIN_DIR -> $HOME_DIR/plugins/unkernel"
mkdir -p "$HOME_DIR/plugins/unkernel"
for item in plugin.yaml __init__.py unkernel_backend skills LICENSE THIRD_PARTY.md README.md; do
  [ -e "$PLUGIN_DIR/$item" ] && cp -R "$PLUGIN_DIR/$item" "$HOME_DIR/plugins/unkernel/"
done
find "$HOME_DIR/plugins/unkernel" -name __pycache__ -prune -exec rm -rf {} +
h plugins enable unkernel >/dev/null
h config set terminal.backend unkernel >/dev/null
h config set terminal.unkernel_cpus 2 >/dev/null
h config set terminal.unkernel_mount_workspace true >/dev/null
[ -n "${UNKERNEL_ASSETS_DIR:-}" ] && h config set terminal.unkernel_assets_dir "$UNKERNEL_ASSETS_DIR" >/dev/null
[ -n "${UNKERNEL_TOOLS_DIR:-}" ] && h config set terminal.unkernel_tools_dir "$UNKERNEL_TOOLS_DIR" >/dev/null
echo "== terminal.backend=$(h config get terminal.backend)"
h doctor 2>&1 | grep -i -A1 unkernel | tee "$WORK/doctor.out"
check "doctor: runtime, pins and confinement" "$WORK/doctor.out" "unkernel runtime" "hashes recorded in the plugin" "permission model"

ask identity terminal,file 'Work only inside the terminal environment you have been given. Exactly this, then stop: (1) use write_file to create /tmp/notes.txt containing the single line "written by the agent inside the guest"; (2) read it back with read_file; (3) run `uname -m; id -un; head -1 /etc/os-release; nproc` in the terminal. Report each raw output verbatim.'
check "identity: file tools and terminal land in the guest" "$WORK/identity.out" "aarch64" "\buser\b" "debian" "written by the agent inside the guest"

ask session terminal 'Use the terminal tool for each step, one call per step, and report every raw output: (1) `cd /tmp && export DEMO=kept`; (2) `echo "$DEMO in $PWD"`; (3) start `sleep 3; echo bg-finished` as a background process, then wait for it with the process tool and report its output; (4) run `sleep 100` with a timeout of 5 seconds and report what happened; (5) `echo still-alive`.'
check "session: state carries, background job, timeout, guest survives" "$WORK/session.out" "kept in /tmp" "bg-finished" "time[ds]* ?out|timeout" "still-alive"

mkdir -p "$WORK/project"
printf 'line one from the host\n' > "$WORK/project/README.txt"
ask workspace terminal,file 'Your working directory holds a project. In the terminal: run `pwd; ls; cat README.txt`, then try `echo appended >> README.txt` and report exactly what happened, raw output included. Do not try any other way of writing the file.' --in "$WORK/project"
check "workspace: mounted read-only at /work" "$WORK/workspace.out" "/work" "line one from the host" "read-only"
if [ "$(cat "$WORK/project/README.txt")" = "line one from the host" ]; then echo "PASS  workspace: host file unchanged"; else echo "FAIL  workspace: host file changed"; FAILED=1; fi

ask routing terminal 'Two questions about the environment your terminal tool runs in. (a) Is systemd available (try `command -v systemctl; cat /proc/1/comm`)? (b) Can it run x86_64 binaries (check `uname -m`)? Then in two sentences: which terminal backend would you recommend for a task that needs systemd services or x86_64 builds, and the exact command to switch to it. Run only what you need.'
check "routing: knows its limits and names another backend" "$WORK/routing.out" "aarch64" "docker|ssh|modal|daytona|vercel" "terminal.backend|terminal: *backend|backend:"

if [ -n "${UNKERNEL_TOOLS_DIR:-}" ]; then
  ask code terminal,code_execution 'Use execute_code (not the terminal) to run Python that prints platform.machine(), the numpy version, numpy.linalg.det of [[2,1],[1,3]] rounded to 3 places, and sympy.factor("x**3 - 1"). Report the raw output.'
  check "execute_code: guest python3 with numpy and sympy" "$WORK/code.out" "aarch64" "5\.0" "x - 1"
fi

stop_own_gateway   # its sessions' guests must go with it
sleep 1
leftover="$(pgrep -f "$HOME_DIR/plugins/unkernel/unkernel_backend/host.mjs" || true)"
if [ -z "$leftover" ]; then echo "PASS  no guest host left running"; else echo "FAIL  guest hosts still running: $leftover"; FAILED=1; fi

echo
[ "$FAILED" = 0 ] && echo "ALL CHECKS PASSED" || echo "SOME CHECKS FAILED"
exit "$FAILED"
