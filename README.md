# hermes-unkernel-plugin

A **terminal backend for [Hermes Agent](https://github.com/NousResearch/hermes-agent)** that runs the
`terminal`, file and `execute_code` tools inside a Linux guest booted by
[unkernel](https://unkernel.dev): a real Linux kernel compiled to WebAssembly, with emulated
**aarch64** user space, running as an unprivileged Node process on your machine.

No Docker daemon, no hypervisor, no cloud account, no credentials. Guest network off by default,
workspace mounted read-only by default.

```bash
hermes plugins install khayyamsaleem/hermes-unkernel-plugin   # or: hermes plugins install unkernel
hermes config set terminal.backend unkernel
hermes doctor
```

## Requirements

- Hermes Agent `>=0.21.6` (the terminal-environment provider seam).
- `plugins.isolation: in_process` — Hermes' default. A plugin backend cannot run under
  `plugins.isolation: host` (the host cannot hand its environment object back to Hermes).
- Node 22+ so `npx` exists, **or** an installed `unkernel` (`npm i -g unkernel`) — the latter is
  faster and works offline (`hermes plugins config unkernel` → `version: ""`).
- macOS or Linux. Not tested on Windows.

Selecting it: `hermes config set terminal.backend unkernel`. **`TERMINAL_ENV=unkernel` on its own is
not enough** — a `terminal.backend` key in `config.yaml` wins over the environment variable
(`tools/terminal_scope.py`: defaults ← `.env` `TERMINAL_*` ← launch overlay ← `config.yaml`), so an
env-var-only test silently keeps running on the host.

## What this gives you

| Surface | Behaviour |
|---|---|
| `terminal`, `execute_code`, `read_file` / `write_file` / `patch` / `search_files` | Commands run in the guest; the file tools go through `execute()` (`uses_host_filesystem` is off), so they see exactly what the guest sees and never touch the host |
| Guest | Debian 13 or Alpine (aarch64), or the base busybox shell. PID 1 is unkernel's `kw-init` — **no systemd** |
| Boot | ~1.8 s to a shell prompt per environment; the guest then stays resident, 0.03–0.1 s per trivial command |
| Host access | None by default: no host filesystem, no inherited environment, no network |
| Workspace | The session workspace is mounted at `/work` **read-only**; `cd` there is tracked and mapped for you |
| Persistence | Off by default (a fresh guest every environment). `persistent_disk: true` gives each Hermes task its own 4 GiB disk in `~/.hermes/sandboxes/unkernel/`, with a durable `/data/user` |
| Dangerous-command approval | Skipped while the sandbox is read-only, and switched **back on** the moment a writable mount is configured — the same rule Docker's backend uses |
| Timeouts / hangs | A command that exceeds its timeout is killed, the guest is restarted, and the result is `exit_code: 124` with `[command exceeded its timeout…]`. A dead guest is reported as `137` and restarted on the next call |
| Output floods | Capped at 8 MiB with `[output truncated at 8 MiB]`, and the command's real exit code is still reported |
| Bundled skill | `unkernel:unkernel-sandbox` — the tool-usage notes the agent loads on demand |

## What the sandbox does and does not do

Measured with `bench/edge_cases.py` (30 probes; full table in [bench/RESULTS.md](bench/RESULTS.md)).
"Host" is this machine with no sandbox, "docker" is `alpine` under OrbStack with `--network none`.

| Probe | Host | Docker | unkernel |
|---|---|---|---|
| Planted canary in the real `$HOME` | **read it** | unreadable | unreadable |
| Host home listing | full (`.aws`, `.ssh`, …) | invisible | invisible (`/Users` does not exist) |
| Environment inherited from the host | **~107 vars** | 5 | **~15** |
| Identity | your user | root (uid 0) | `user` (uid 1000) |
| Read a root-only directory (`/root`) | — | yes (root) | `Permission denied` |
| Write to `/` | no | yes (root) | no |
| Network | internet + localhost | none | none with `--no-net` |
| Guest → host loopback | — | — | **reachable when the network is on**: the documented gateway `10.0.2.2` *is* host `127.0.0.1` (verified by fetching a host-bound server) |

Verified guarantees:

- **The read-only mount cannot be written.** `touch /work/x` fails, and so does
  `sudo -n mount -o remount,rw /work` followed by a write — the host directory is untouched.
- **The host canary is unreachable** and the host environment is not inherited.
- **A runaway guest is bounded**: `--cpus 2` keeps the guest process at that many cores, and an
  allocation past `mem_mb` is OOM-killed inside the guest (`Killed`) without panicking the kernel.
- **Two environments are isolated from each other** (a file written in one is absent in the other).

Honest limits:

- **aarch64 only.** x86_64 binaries, Docker images, npm native prebuilds and Electron apps do not
  run. This is the one that will bite: keep this backend opt-in, not your default.
- **No systemd**, so services, units and `systemctl` are meaningless.
- **CPU-bound work is expensive**: ~10× slower than an `alpine` container and ~100× slower than
  native (see Performance).
- **`export` does not persist** between commands (each runs in its own subshell, which is what stops
  an `exit` from killing the console). `cd` **does** persist — a leading `cd` in a command moves the
  tracked cwd, the way the built-in backends do. Docker replays a full env snapshot; this backend
  does not (yet).
- **No background processes and no Bot Desktop.** `terminal(background=true)` and the
  `computer_use` / browser-follows-the-terminal features need `start_process` / `attach_process` /
  `stop_process` and an `exec_prefix()`; this environment is duck-typed, so those surfaces are not
  available in the guest (subclassing `BaseEnvironment` is the follow-up for full parity).
- **The `--data` disk is root-owned** (upstream): `/data` is mode 755 owned by root, so
  `touch /data/x` fails as the guest user. The backend chowns `/data/user` at boot as a workaround —
  see [docs/UPSTREAM-FINDINGS.md](docs/UPSTREAM-FINDINGS.md).
- **A `/dev/vsock` node is visible** to guest code even with `--no-net` (the kernel's host vsock
  channel). Not exploitable by anything in the base image, but it is a channel `--no-net` does not
  close.
- **The trust boundary is unkernel's wasm module plus its Node glue.** It is young and unaudited:
  treat this as "throwaway box", not "hardened sandbox for hostile code". For that, use the
  container/remote backends with an egress allowlist.

## Performance

Measured on a MacBook Air M1 / macOS 27.2.1, Node 25, alpino image cached, guest at `--cpus 2 --mem 1024`.
Median of 3, seconds. Full method and raw JSON: [bench/RESULTS.md](bench/RESULTS.md).

| Workload | Host | `docker` alpine | unkernel (boot per command) | unkernel (resident guest) |
|---|---|---|---|---|
| `echo hi` | 0.01 | 0.28 (cold container) | 4.4 | 1.8 once, then **0.03–0.10** |
| `seq 1 200000 \| wc -l` | — | — | — | 0.65 |
| 2M-int awk sum | 0.10 | 1.31 | ~12 | 12.4 |
| `apk add python3` + 2M python sum | 0.07 (preinstalled) | 1.72 | 15.2 | — |

Two conclusions drive the design: **keep the guest resident** (≈50–60× cheaper per command than
booting per command) and **do not send CPU-bound work into it**.

What it is good at (resident guest, median): `echo` 0.08 s · 1 MiB write+read 0.17 s ·
`grep -rl` over 200 files 0.19 s · 200-process fan-out 0.20 s · `seq 1e5 | wc -l` 1.9 s ·
sha256 of 64 MiB 3.2 s · `gzip -9` 8 MiB 2.3 s · `apk add jq` 6.3 s.
What it is bad at: `sort` over 1M numbers 20.6 s, a 2M-int `awk` sum 12–35 s, and anything x86_64.
The full matrix, the adversarial probes and the raw JSON are in [bench/RESULTS.md](bench/RESULTS.md).

## Configuration

`hermes plugins config unkernel`, or `terminal.unkernel_*` keys in `config.yaml`, or `UNKERNEL_*`
in the environment.

| Key | Default | Effect |
|---|---|---|
| `distro` | `alpine` | `alpine` (4 MB image), `debian` (57 MB), `none` (base busybox shell) |
| `version` | `0.2.0-261127-3b71fa5` | npm version pinned into `npx -y unkernel@<version>`; `""` uses an `unkernel` on PATH |
| `mem_mb` | `1024` | Guest memory; allocations past it are OOM-killed inside the guest |
| `cpus` | `2` | Guest CPUs (SMP kernel, one Web Worker each) |
| `network` | `false` | Guest network. With it on the guest also reaches the host's loopback |
| `mount_workspace` | `true` | Mount the session workspace at `/work` |
| `workspace_writable` | `false` | Read-write mount. Turning it on also turns dangerous-command approvals back on |
| `persistent_disk` | `false` | Per-task 4 GiB disk under `sandbox_dir`, with a durable `/data/user` |
| `sandbox_dir` | `~/.hermes/sandboxes/unkernel` | Where persistent disks live |

## Disclosure

- **No credentials**, no tokens, no account. The plugin has no `requires_env`.
- **Network calls**: `npx` fetches the pinned `unkernel` package from npm on first use (npm verifies
  the tarball's sha512), and unkernel then fetches its guest image from its GitHub release into
  `~/.cache/unkernel`, checked against the release's `distros.json`. Nothing else leaves the machine.
  Guest traffic only exists when `network: true`.
- **No self-update.** The repository is pinned by commit SHA in the catalog; the runtime is pinned by
  version. Bumping either is a deliberate commit/PR here.
- **No host paths are written.** With `mount_workspace: true` the mount is read-only unless you turn
  that off.

## Development

```bash
python -m venv .venv && .venv/bin/pip install pytest
export HERMES_AGENT_REPO=~/.hermes/hermes-agent

.venv/bin/python -m pytest -q                    # 24 tests: protocol + provider + integration
UNKERNEL_RUN_INTEGRATION=1 .venv/bin/python -m pytest -q tests/test_hermes_integration.py
./bench/e2e.sh                                   # 13 checks through Hermes' real factory + a real guest
.venv/bin/python bench/edge_cases.py             # 30 adversarial probes (exit 1 on any BUG)
.venv/bin/python bench/measure.py --all          # the use-case matrix
hermes plugins validate .                        # the catalog admission gate
```

`bench/e2e.sh` is the canonical end-to-end: it registers the provider in
`agent.terminal_env_registry`, builds the environment through
`tools.terminal_tool_backends._create_environment` — the same factory the terminal tool calls — and
runs a command in a real guest, asserting the guest's `aarch64`/`user` answers and that the session
directory is mounted read-only at `/work`. No model provider is involved, so it is deterministic
(and it is what caught the two mount bugs listed in `bench/RESULTS.md`).

The unit tests drive a fake guest console (`tests/fake_guest.py`) that reproduces the three
behaviours that make unkernel non-obvious — a prompt with no trailing newline, the tty echo, and
arbitrary bytes — so the protocol regressions found on real hardware stay pinned in CI.

## Layout

```
__init__.py              directory-install shim (re-exports from the package)
plugin.yaml              manifest: kind: backend, config_schema, no python dependencies
unkernel_backend/
  __init__.py            register(ctx): provider + bundled skills
  provider.py            classification, settings, probe/doctor, environment creation
  unkernel_env.py        the resident-guest driver (marker protocol, caps, timeouts)
skills/unkernel-sandbox/ the skill the agent loads on demand
bench/                   use-case matrix + adversarial probes + raw results
tests/                   hermetic protocol tests and the fake console
docs/UPSTREAM-FINDINGS.md  what the probes proved about upstream unkernel
```

## License

MIT (this plugin). unkernel is GPL-2.0-or-later / MIT and is downloaded at runtime, not
distributed here — see [THIRD_PARTY.md](THIRD_PARTY.md).
