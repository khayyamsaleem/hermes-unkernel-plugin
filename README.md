# hermes-unkernel-plugin

A terminal backend for [Hermes Agent](https://github.com/NousResearch/hermes-agent) that runs your
shell commands inside a Linux guest booted by [unkernel](https://unkernel.dev), a real Linux kernel
compiled to WebAssembly with an emulated aarch64 user space. `terminal`, the file tools and
`execute_code` all land in that guest instead of on your machine.

There is no Docker daemon, no VM, no cloud account and no credentials. The guest starts with its
network off and your workspace mounted read-only.

```bash
hermes plugins install khayyamsaleem/hermes-unkernel-plugin
hermes config set terminal.backend unkernel
hermes doctor
```

## Requirements

- Hermes Agent `>=0.21.6`, for the terminal-environment provider seam.
- `plugins.isolation: in_process`, which is Hermes' default. Under `plugins.isolation: host` a plugin
  backend cannot run at all: the host cannot hand its environment object back to Hermes.
- Node 22+ so `npx` exists, or an `unkernel` binary on PATH (`npm i -g unkernel`). The binary is
  faster and works offline; set `version` to `""` to use that instead of npx.
- macOS or Linux. I have not tried Windows.

Switch with `hermes config set terminal.backend unkernel`. Setting `TERMINAL_ENV=unkernel` on its own
does nothing, because a `terminal.backend` key in `config.yaml` wins over the environment variable.
`tools/terminal_scope.py` resolves defaults, then `.env`, then the launch overlay, then `config.yaml`.
I lost an afternoon to that one: my first end-to-end test reported the host's `arm64` and my own
username and still looked like it passed.

The switch also takes effect in a **new** session, not the one you are in. With `terminal.backend` set
to `unkernel`, this repo's own test session kept running commands on the host, while a fresh
`hermes doctor` process resolved the guest immediately and reported the plugin's runtime, cached image
and isolation rows. So set the backend and start a session, rather than expecting the current one to
move.

## What runs where

| Surface | Behaviour |
|---|---|
| `terminal`, `execute_code`, `read_file`, `write_file`, `patch`, `search_files` | Commands run in the guest. The file tools go through `execute()` (`uses_host_filesystem` is off), so they see exactly what the guest sees and never touch the host |
| Guest | Debian 13 or Alpine (aarch64), or the base busybox shell. PID 1 is unkernel's `kw-init`, so there is no systemd |
| Boot | About 1.8 s to a shell prompt. The guest then stays resident and a trivial command costs 0.03 to 0.10 s |
| Host access | None by default. No host filesystem, no inherited environment, no network |
| Workspace | Your session workspace is mounted at `/work` read-only, and `cd` into it is tracked |
| Persistence | Off by default, so every environment gets a fresh guest. `persistent_disk: true` gives each task its own 4 GiB disk under the active profile's `sandboxes/unkernel/` directory with a durable `/data/user` |
| Dangerous-command approval | Skipped while the sandbox is read-only and offline, and switched back on as soon as a writable mount or `network: true` is configured |
| Timeouts | A command past its timeout is killed and the guest restarted; you get `exit_code: 124` with `[command exceeded its timeout...]`. A guest that dies is reported as `137` and replaced on the next call |
| Output floods | Capped at 8 MiB, marked `[output truncated at 8 MiB]`, and the real exit code is still reported |
| Bundled skill | `unkernel:unkernel-sandbox`, loaded on demand |

## Isolation, field-tested

`bench/edge_cases.py` runs 30 adversarial probes. The full table is in
[bench/RESULTS.md](bench/RESULTS.md); here is the containment part, with "host" meaning this machine
with no sandbox and "docker" meaning `alpine` under OrbStack with `--network none`.

| Probe | Host | Docker | unkernel |
|---|---|---|---|
| Planted canary in the real `$HOME` | read it | unreadable | unreadable |
| Host home listing | full (`.aws`, `.ssh`, and the rest) | invisible | invisible (`/Users` does not exist) |
| Environment inherited from the host | ~107 vars | 5 | ~15 |
| Identity | your user | root (uid 0) | `user` (uid 1000) |
| Read a root-only directory (`/root`) | n/a | yes | `Permission denied` |
| Write to `/` | no | yes | no |
| Network | internet and localhost | none | none with `--no-net` |
| Guest to host loopback | n/a | n/a | reachable when the network is on: the documented gateway `10.0.2.2` is host `127.0.0.1` |

What holds, as far as I can tell:

- The read-only mount resists writing. `touch /work/x` fails, and so does an elevation attempt with
  `mount -o remount,rw` followed by another write. The host directory comes out untouched.
- The host canary is unreadable and the host environment is not inherited.
- A runaway guest stays bounded. `--cpus 2` caps the guest process at about two cores, and `mem_mb`
  holds: the guest never grows past it and the kernel does not panic. Do not wait for a clean `Killed`
  message though, since a probe expecting one has also seen the command hit its timeout instead.
- Two environments cannot see each other's files.

What I would not rely on:

- **aarch64 only, with one escape hatch.** x86_64 binaries, Docker images and npm native prebuilds do
  not run. Static x86_64 binaries can be made to run if you install an emulator in the guest first
  (`qemu-x86_64` from Alpine's community repo, needs the network), and dynamically linked ones still
  cannot. This is the limit that bites, so keep the backend opt-in rather than your default.
- **No systemd.** PID 1 is `kw-init`; services and units are not a thing here.
- **CPU-bound work is slow**, roughly 10× slower than an `alpine` container and 100× slower than
  native. Numbers below.
- **`export` does not survive between commands.** Each command runs in its own subshell, which is
  what keeps an `exit` from killing the console. `cd` does survive: a leading `cd` moves the tracked
  cwd, the way the built-in backends do it. Docker replays an env snapshot and this backend does not,
  yet.
- **No background processes and no Bot Desktop.** `terminal(background=true)` and the
  browser-follows-the-terminal features need `start_process`, `attach_process`, `stop_process` and an
  `exec_prefix()`. This environment is duck-typed, so those surfaces are missing. Subclassing
  `BaseEnvironment` is the follow-up if someone needs them.
- **The `--data` disk is root-owned upstream.** `/data` is mode 755 owned by root, so `touch /data/x`
  fails as the guest user. The backend chowns `/data/user` at boot to work around it, and the details
  are in [docs/UPSTREAM-FINDINGS.md](docs/UPSTREAM-FINDINGS.md).
- **`/dev/vsock` stays visible with `--no-net`.** Nothing in the base image speaks vsock, but it is a
  channel the flag does not close.
- **The trust boundary is unkernel's wasm module and its Node glue**, which is young and unaudited.
  Treat this as a throwaway box, not as a hardened sandbox for hostile code. For that, use the
  container or remote backends with an egress allowlist.

## Performance

Measured on a MacBook Air M1, macOS 27.2.1, Node 25, the alpine image already cached, guest at
`--cpus 2 --mem 1024`. Median of three runs, in seconds. Method and raw JSON in
[bench/RESULTS.md](bench/RESULTS.md).

| Workload | Host | docker alpine | unkernel, boot per command | unkernel, resident guest |
|---|---|---|---|---|
| `echo hi` | 0.01 | 0.28 (cold container) | 4.4 | 1.8 once, then 0.03 to 0.10 |
| `seq 1 200000 \| wc -l` | | | | 0.65 |
| 2M-int awk sum | 0.10 | 1.31 | ~12 | 12.4 |
| `apk add python3` then a 2M python sum | 0.07 (preinstalled) | 1.72 | 15.2 | |

Two things fall out of that table. Keep the guest resident, because booting per command is 50 to 60
times more expensive. And keep compute-heavy work out of it.

Split by what it is good at, in the resident guest: `echo` 0.08 s, a 1 MiB write and read 0.17 s,
`grep -rl` across 200 files 0.19 s, 200 processes plus `wait` 0.20 s, `seq 1e5 | wc -l` 1.9 s,
sha256 over 64 MiB 3.2 s, `gzip -9` over 8 MiB 2.3 s, `apk add jq` 6.3 s.

What it is bad at: `sort` over a million numbers takes 20.6 s, a 2M-int `awk` sum takes 12 to 35 s,
and anything x86_64 does not run at all.

## Compiled payloads: build outside, mount in

A toolchain install is the slowest thing to do in the guest: Debian 13 took roughly ten minutes to
unpack Go, gcc and libblkid-dev at emulated speed, and another fifteen went into the first build
compiling the standard library into `GOCACHE`. Neither cost is necessary when the binary already
exists elsewhere. `--mount` is a plain host-directory mount, so anything in that directory at boot is
simply there and the guest only has to run it.

```bash
mkdir -p /tmp/guest-bin
docker run --rm --platform linux/arm64 -v "$PWD":/src -v /tmp/guest-bin:/out -w /src debian:13 \
  sh -c 'apt-get update -qq && apt-get install -y -qq golang-go gcc libblkid-dev pkg-config \
    && go build -o /out/blkidscan ./cmd/blkidscan'

npx -y unkernel --distro debian --mount /tmp/guest-bin:/tools:ro \
  --input '{3}/tools/blkidscan /dev/wda\n{1}poweroff\n'
```

Mounts are fixed at boot, so decide the directory before starting a guest; there is no way to add
files to a running one. The backend itself offers only `/work`, plus `/data/user` when
`persistent_disk` is on.

Three things decide whether a mounted binary runs:

- **Architecture.** `linux/arm64`, built in an arm64 container rather than cross-compiled.
- **ABI.** Build against the guest's distro, as above, or link statically. A binary linked against a
  newer glibc can fail on symbol versions, and every shared library it needs must exist in the image.
  The guest carries glibc, libblkid, libcryptsetup and the usual base libraries.
- **Writability.** Keep `:ro`. Without it the mount is read-write and writes land in the host
  directory (verified), which is what you want for results and not what you want for a source tree.

That read-write mount is also the cheapest way to get results out of a run: one file per case, read on
the host afterwards. Scraping the console instead needs a sentinel after every command, because a
second line typed into the guest is echoed but not executed, and one command that waits on a prompt
silences the run until its timeout. The CLI takes a `--mount` per directory, so a read-only source
tree next to a read-write results directory works there. This backend has the single `/work` mount,
writable only when `workspace_writable` is on, which re-arms dangerous-command approvals.

### `tools_dir`: payloads on PATH, with the network still off

`tools_dir` is the backend's second mount: a host directory mounted read-only at `/opt/tools`, whatever
`workspace_writable` says. At boot, everything in its `bin/` is linked into `~/.local/bin`, which is
already on the guest's PATH, so the tools are found with no `export` (exports do not survive between
commands here). A configured `tools_dir` that does not exist fails environment creation, so a guest
never boots silently without it.

This is how `execute_code` gets a `python3` in an offline guest: neither image ships one, and
`execute_code` needs it on PATH. A standalone aarch64 build from
[python-build-standalone](https://github.com/astral-sh/python-build-standalone) runs as is on the
Debian image (it links against glibc, so not on Alpine), and wheels can be cross-installed from any
host with pip:

```bash
mkdir -p tools/bin
curl -fsSL "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.13.18%2B20261215-aarch64-unknown-linux-gnu-install_only.tar.gz" \
  | tar -xz -C tools                      # check the release's sha256 first
printf '#!/bin/sh\nexec /opt/tools/python/bin/python3 "$@"\n' > tools/bin/python3 && chmod 755 tools/bin/python3
pip install --target tools/python/lib/python3.13/site-packages --only-binary=:all: \
  --platform manylinux_2_28_aarch64 --platform manylinux2014_aarch64 --python-version 3.13 \
  numpy sympy
hermes config set terminal.unkernel_distro debian
hermes config set terminal.unkernel_tools_dir "$PWD/tools"
```

Measured on a Ryzen 5 5600X, Debian guest, `--cpus 2 --mem 2048`, Node 26: `python3` starts in under a
second, `import numpy` plus a small sum takes about 6 s, a `sympy.factor` about 2 s, and
`touch /opt/tools/x` fails with `Read-only file system`.

## When this is the wrong backend

The guest cannot do everything, so the plugin says so in three places: the environment description the
model always sees, the lines `hermes setup` prints, and the bundled skill. That skill carries this
table.

| The task needs | Use instead | Switch with |
|---|---|---|
| x86_64 binaries, container images, npm native prebuilds | Docker, or the host itself | `hermes config set terminal.backend docker` |
| systemd units, services, `systemctl` | Docker, Modal, Daytona, Vercel Sandbox, SSH | `hermes config set terminal.backend docker` (or `modal`, and so on) |
| Serious CPU: builds, compilers, benchmarks, big test suites | Docker, or the host itself | `hermes config set terminal.backend docker` |
| A cloud sandbox with its own egress policy, or more memory | Modal, Daytona, Vercel Sandbox | `hermes config set terminal.backend modal` (or `daytona`) |
| A long-lived remote box with your own tooling | SSH | `hermes config set terminal.backend ssh` |
| This machine, no sandbox at all | local | `hermes config set terminal.backend local` |

One caveat about how that advice reaches the model: a plugin-bundled skill is not in the system
prompt's skill index, so it only loads if something asks for it. The environment description is what
the model always has, which is why the short version lives there too.

`bench/capability_probes.py` tests the "bad at" list instead of asserting it. It checks for a service
manager, cgroup v2 writability, running an x86_64 binary through `qemu-user`, and whether a shell
background job outlives the command that started it. Results land in `bench/capabilities-*.json`.

## Configuration

Set these with `hermes plugins config unkernel`, or as `terminal.unkernel_*` keys in `config.yaml`,
or as `UNKERNEL_*` in the environment.

| Key | Default | Effect |
|---|---|---|
| `distro` | `alpine` | `alpine` (4 MB image), `debian` (57 MB) or `none` (base busybox shell) |
| `version` | `0.2.0-261127-3b71fa5` | npm version pinned into `npx -y unkernel@<version>`. Empty uses an `unkernel` on PATH |
| `mem_mb` | `1024` | Guest memory. Allocations past it are OOM-killed inside the guest |
| `cpus` | `2` | Guest CPUs, one Web Worker each |
| `network` | `false` | Guest network. With it on, the guest can also reach the host's loopback, so dangerous-command approvals stay on |
| `mount_workspace` | `true` | Mount the session workspace at `/work` |
| `workspace_writable` | `false` | Read-write mount. Turning it on also turns dangerous-command approvals back on |
| `persistent_disk` | `false` | Per-task 4 GiB disk under `sandbox_dir`, with a durable `/data/user` |
| `sandbox_dir` | `""` (active profile's `sandboxes/unkernel`) | Where those disks live; resolved per call from `hermes_constants.get_hermes_home()` when empty |
| `tools_dir` | `""` | Host directory mounted read-only at `/opt/tools`, its `bin/` linked onto PATH at boot. A configured directory that is missing fails environment creation |

Hermes also hands every backend its generic `terminal.container_memory`, `container_cpu` and
`container_persistent`. A value there overrides `mem_mb`, `cpus` and `persistent_disk` only when it
differs from Hermes's own default (5120, 1, `true`, sized for Docker), because core sends those
defaults whether or not anyone set them. Memory is capped at 4096 MiB, the most a wasm32 kernel can
address.

## Disclosure

- No credentials, tokens or accounts. The plugin declares no `requires_env`.
- Network calls: `npx` fetches the pinned `unkernel` package from npm the first time (npm checks the
  tarball's sha512), then unkernel fetches its guest image from its GitHub release into
  `~/.cache/unkernel`, verified against the release's `distros.json`. Nothing else leaves the machine,
  and guest traffic only exists if you turn `network` on.
- No self-updater. The catalog pins this repository by commit SHA and the runtime by version, so
  moving either is a deliberate commit or PR.
- No host paths are written. With `mount_workspace: true` the mount stays read-only unless you change
  `workspace_writable`.

## Development

```bash
python -m venv .venv && .venv/bin/pip install pytest
export HERMES_AGENT_REPO=~/.hermes/hermes-agent

.venv/bin/python -m pytest -q                    # 24 tests: protocol, provider, integration
UNKERNEL_RUN_INTEGRATION=1 .venv/bin/python -m pytest -q tests/test_hermes_integration.py
./bench/e2e.sh                                   # 13 checks through Hermes' own factory, plus a real guest
.venv/bin/python bench/edge_cases.py             # 30 adversarial probes, exit 1 on any BUG
.venv/bin/python bench/capability_probes.py      # systemd, cgroups, qemu-user, background jobs
.venv/bin/python bench/measure.py --all          # the use-case matrix
./bench/live_use.sh                              # a real agent session through the backend (needs a model)
hermes plugins validate .                        # the catalog admission gate
```

`bench/e2e.sh` is the one to run first. It registers the provider in
`agent.terminal_env_registry`, builds the environment through
`tools.terminal_tool_backends._create_environment` (the same factory the terminal tool calls), and
asserts that a real guest answers `aarch64` and `user` with the session directory at `/work`. No model
provider is involved, so it is deterministic, and it is what caught the two mount bugs recorded in
`bench/RESULTS.md`.

The unit tests drive a fake guest console in `tests/fake_guest.py` that reproduces the three things
that make unkernel awkward to drive: a prompt with no trailing newline, the tty echo, and arbitrary
bytes. The protocol bugs I hit on real hardware stay pinned there.

## Layout

```
__init__.py                directory-install shim (re-exports from the package)
plugin.yaml                manifest: kind: backend, config_schema, no python dependencies
unkernel_backend/
  __init__.py              register(ctx): the provider and the bundled skills
  provider.py              classification, settings, probe/doctor, environment creation
  unkernel_env.py          the resident-guest driver: marker protocol, caps, timeouts
skills/unkernel-sandbox/   the skill the agent loads on demand
bench/                     use-case matrix, adversarial probes, capability probes, raw results
tests/                     hermetic protocol tests, the fake console, and the verifier
docs/UPSTREAM-FINDINGS.md  what the probes proved about upstream unkernel
```

## Thanks

None of this exists without [unkernel](https://unkernel.dev). That is
[Pooya Parsa](https://x.com/_pi0_)'s work, [@_pi0_](https://x.com/_pi0_) on X and
[pi0](https://github.com/pi0) on GitHub, sponsored by
[Vercel's open source program](https://vercel.com/open-source-program). He put a working Linux kernel
inside a WebAssembly module and made it boot to a shell in about a second, which is a considerably
harder trick than this plugin wrapping it in a Hermes backend. The upstream
[README](https://github.com/pithings/unkernel) credits the projects it grew from, including
[Kernarium](https://github.com/imxieyi/Kernarium), [linux-wasm](https://github.com/joelseverin/linux-wasm),
[iSH](https://github.com/ish-app/ish) and [v86](https://github.com/copy/v86).

## License

MIT for this plugin. unkernel is GPL-2.0-or-later with an MIT SDK, and it is downloaded at runtime
rather than distributed here. See [THIRD_PARTY.md](THIRD_PARTY.md).
