# hermes-unkernel-plugin

A terminal backend for [Hermes Agent](https://github.com/NousResearch/hermes-agent) that runs your
shell commands inside a Linux guest booted by [unkernel](https://unkernel.dev), a real Linux kernel
compiled to WebAssembly with an emulated aarch64 user space. `terminal`, the file tools and
`execute_code` all land in that guest instead of on your machine.

There is no Docker daemon, no VM, no cloud account and no credentials. The guest starts with its
network off and your workspace mounted read-only, the Node process hosting it runs under Node's
permission model, and unkernel's package and guest images are pinned by hash.

```bash
hermes plugins install khayyamsaleem/hermes-unkernel-plugin
hermes config set terminal.backend unkernel
hermes doctor
```

## Requirements

- Hermes Agent `>=1.0.8`, for the `ScriptBackend` seam: Hermes's own shell machinery (session
  snapshot, exports, cwd, timeouts, `/stop`, background processes) runs on top of this backend.
- `plugins.isolation: in_process`, which is Hermes' default. A `ScriptBackend` hands Hermes a live
  process handle, which cannot cross the plugin host, so `plugins.isolation: host` refuses it.
- Node 24+ on PATH (unkernel's own requirement). Node 25+ also lets the permission model deny the
  host process sockets while the guest network is off.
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
| Guest | Debian 13 (default) or Alpine, aarch64. PID 1 is unkernel's `kw-init`, so there is no systemd. Hermes's shell needs bash, which only the Debian image has |
| Boot | 0.3 to 0.5 s to a usable guest on an M1, once the image is verified. The guest then stays resident and a command costs about 30 ms |
| Session state | Hermes's own: the login snapshot, `export`s and `cd` carry from one command to the next, exactly as on Docker or SSH |
| Host access | None by default. No host filesystem, no inherited environment, no network |
| Workspace | The session's working directory, when it is a real host directory (never `/`), is mounted at `/work` read-only |
| Persistence | Off by default, so every environment gets a fresh guest. `persistent_disk: true` gives each task its own 4 GiB disk under the active profile's `sandboxes/unkernel/` directory with a durable `/data/user` |
| Dangerous-command approval | Skipped while the sandbox is read-only and offline, and switched back on as soon as a writable mount or `network: true` is configured |
| Timeouts and `/stop` | The command and its process group are killed (about 15 ms); the guest, its files and its background jobs stay. A guest that dies is replaced on the next command, and Hermes tells the model the environment was recreated |
| Background processes | Supported: `terminal(background=true)` runs through Hermes's process registry, in a process group of its own |
| Output | Streamed with flow control: a program that prints faster than Hermes reads is paused, not buffered without bound |
| Bundled skill | `unkernel:unkernel-sandbox`, loaded on demand |

## How commands reach the guest

`unkernel_backend/host.mjs` boots the guest with unkernel's Node SDK and runs each command Hermes
asks for as its own guest process, on stdin/stdout pipes over vsock (served by the guest's `kwtty`).
The plugin speaks JSON lines to it. Every command gets its real exit status, its own output and its
own kill, and any number can run at once. Nothing is typed into or scraped off the guest console.

The backend is a Hermes `ScriptBackend`: `start()` returns a process handle with a real pipe for
`stdout`, so Hermes's own wait loop, drain, timeout and interrupt handling apply unchanged. Two rules
keep that handle honest. It reports an exit only after every byte of output is in the pipe, because
Hermes stops draining shortly after a process exits. And it has no `pid`: on a wedged wait Hermes
kills `proc.pid`'s process tree on the host, where a guest pid would name an unrelated process.

The Node process runs under `node --permission`. It may read only unkernel's package, the guest image,
its mounts and its own script, and write only a writable workspace and the data-disk directory. It
cannot start processes or load addons, and with the network off on Node 25+ it cannot open sockets.
Worker threads, where the kernel and the 9p file server run, inherit all of it: a mount outside the
allowlist reads as I/O errors, and a host symlink in a mount stays a symlink that is never followed.
It runs in its own session and shuts the guest down when the plugin's pipe closes, so it never
outlives Hermes.

## Pinned downloads

unkernel's CLI resolves its runtime at run time: `npx` asks the registry, and every boot downloads
the release's `distros.json` and checks the image against whatever that file says that day. This
plugin records, per unkernel version, the npm package's sha512 integrity and each image's size and
sha256 (`unkernel_backend/assets.py`, `PINS`). It downloads each file once, refuses any that does not
match, and boots the guest from the verified local copy, so a boot needs no network at all.

For a host that should not download anything at run time (an image build, an offline machine),
prepare the files ahead of time and point `assets_dir` at them. The script needs only Python:

```bash
python3 -I unkernel_backend/assets.py fetch --dest /srv/unkernel-assets --distro debian
hermes config set terminal.unkernel_assets_dir /srv/unkernel-assets
```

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
- **No Bot Desktop or browser in the guest.** Those follow the terminal only into a backend with an
  `exec_prefix()` (`supports_streams`), and this one is a `ScriptBackend`.
- **The `--data` disk is root-owned upstream.** `/data` is mode 755 owned by root, so `touch /data/x`
  fails as the guest user. The backend chowns `/data/user` at boot to work around it, and the details
  are in [docs/UPSTREAM-FINDINGS.md](docs/UPSTREAM-FINDINGS.md).
- **vsock is how commands arrive.** With the network off, `/dev/vsock` is the guest's one channel
  to the host: the SDK's command server (`kwtty`) and the 9p mounts. Nothing else listens on the host
  side.
- **The trust boundary is unkernel's wasm module and its Node glue**, which is young and unaudited.
  The permission model narrows what a guest that escaped into the Node process could touch, but
  treat this as a throwaway box, not as a hardened sandbox for hostile code. For that, use the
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
already on the guest's PATH, so the tools are found with no `export`. A configured `tools_dir` that does not exist fails environment creation, so a guest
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
| `distro` | `debian` | `debian` (78 MB image) or `alpine` (4 MB, needs a bash in `tools_dir/bin`) |
| `version` | `0.2.0-261127-3b71fa5` | The unkernel release; its package and image hashes are recorded in the plugin |
| `allow_unpinned` | `false` | Allow a version without recorded hashes, trusting npm's integrity and the release's `distros.json` as they are at download time |
| `assets_dir` | `""` | Read-only directory of prepared runtime files (`assets.py fetch`), read first and never written |
| `cache_dir` | `""` (active profile's `cache/unkernel`) | Where missing runtime files are downloaded |
| `node_permissions` | `true` | Run the Node host under Node's permission model |
| `mem_mb` | `1024` | Guest memory, at most 4096. Allocations past it are OOM-killed inside the guest |
| `cpus` | `1` | Guest CPUs. More than one boots the SMP kernel built from the bundle's patch |
| `network` | `false` | Guest network. With it on, the guest can also reach the host's loopback, so dangerous-command approvals stay on |
| `mount_workspace` | `true` | Mount the session's working directory at `/work` |
| `workspace_writable` | `false` | Read-write mount. Turning it on also turns dangerous-command approvals back on |
| `persistent_disk` | `false` | Per-task 4 GiB disk under `sandbox_dir`, with a durable `/data/user` |
| `sandbox_dir` | `""` (active profile's `sandboxes/unkernel`) | Where those disks live |
| `tools_dir` | `""` | Host directory mounted read-only at `/opt/tools`, its `bin/` linked onto PATH at boot. A configured directory that is missing fails environment creation |

A per-task image (`<backend>_image` from a batch run) may name a known distro or an absolute path to
a local image file; URLs and anything else are refused.

Hermes also hands every backend its generic `terminal.container_memory`, `container_cpu` and
`container_persistent`. A value there overrides `mem_mb`, `cpus` and `persistent_disk` only when it
differs from Hermes's own default (5120, 1, `true`, sized for Docker), because core sends those
defaults whether or not anyone set them. Memory is capped at 4096 MiB, the most a wasm32 kernel can
address.

## Disclosure

- No credentials, tokens or accounts. The plugin declares no `requires_env`.
- Network calls: the first use downloads the `unkernel` package from registry.npmjs.org and the
  guest image from its GitHub release, each checked against a hash recorded in this plugin, into
  `cache_dir`. With `assets_dir` prepared, nothing is downloaded. Nothing else leaves the machine,
  and guest traffic only exists if you turn `network` on.
- Runs `node` (the unkernel host) as a child process with PATH, HOME, user and locale only, under
  Node's permission model unless `node_permissions` is off.
- No self-updater. The catalog pins this repository by commit SHA and the runtime by version, so
  moving either is a deliberate commit or PR.
- No host paths are written. With `mount_workspace: true` the mount stays read-only unless you change
  `workspace_writable`.

## Development

The unit tests need Hermes importable with its dependencies. Hermes runs on its own Python, so make a
venv from that interpreter that also sees Hermes's packages:

```bash
python -m venv --system-site-packages .venv-hermes && .venv-hermes/bin/pip install pytest
# then a .pth file in its site-packages listing ~/.hermes/hermes-agent and Hermes's venv site-packages

.venv-hermes/bin/python -m pytest -q             # host protocol, backend under TransportShell, provider, assets
UNKERNEL_RUN_INTEGRATION=1 UNKERNEL_ASSETS_DIR=/srv/unkernel-assets \
  .venv-hermes/bin/python -m pytest -q tests/test_hermes_integration.py   # a real guest, through Hermes's factory
.venv-hermes/bin/python tests/verify_backend.py  # the same wiring, as a checklist
hermes plugins validate .                        # the catalog admission gate
```

`tests/fake_host.py` speaks host.mjs's protocol but runs programs on this machine, so the tests can
drive the process handle, flow control, kills, boot failures and a host that dies, and run Hermes's
real `TransportShell` on top: exports and `cd` carried between commands, a timeout that leaves the
guest up, background processes, and a dead guest replaced with `environment_recreated` set. The
integration tests boot a real guest under the permission model.

`bench/` holds the measurements and adversarial probes from the console-driven 0.1 series, run
against the unkernel CLI directly.

## Layout

```
__init__.py                directory-install shim (re-exports from the package)
plugin.yaml                manifest: kind: backend, config_schema, no python dependencies
unkernel_backend/
  __init__.py              register(ctx): the provider and the bundled skills
  provider.py              classification, settings, probe/doctor, environment creation
  backend.py               the ScriptBackend, the guest spec and the confined node command line
  host.py                  the plugin's side of host.mjs: GuestHost and the process handle
  host.mjs                 boots the guest with unkernel's SDK and runs commands over vsock pipes
  assets.py                pinned, verified downloads of the package and images (stdlib only)
skills/unkernel-sandbox/   the skill the agent loads on demand
bench/                     use-case matrix, adversarial probes, capability probes, raw results
tests/                     fake host, unit tests, the real-guest integration tests and the verifier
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
