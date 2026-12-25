# hermes-unkernel-plugin

A terminal backend for [Hermes Agent](https://github.com/NousResearch/hermes-agent) that runs your
shell commands inside a Linux guest booted by [unkernel](https://unkernel.dev), a real Linux kernel
compiled to WebAssembly with an emulated aarch64 user space. `terminal`, the file tools and
`execute_code` all land in that guest instead of on your machine.

There is no Docker daemon, no VM, no cloud account and no credentials. By default the guest has no
network and no host directory, the Node process hosting it runs under Node's permission model, and
unkernel's package and guest images are pinned by hash.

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

The switch takes effect in a **new** session. Setting `TERMINAL_ENV=unkernel` on its own does nothing:
a `terminal.backend` key in `config.yaml` wins over the environment variable. A running gateway keeps
the plugin version it loaded at startup, for every profile it serves, so restart it after an update.

## What runs where

| Surface | Behaviour |
|---|---|
| `terminal`, `execute_code`, `read_file`, `write_file`, `patch`, `search_files` | Commands run in the guest. The file tools go through `execute()` (`uses_host_filesystem` is off), so they see exactly what the guest sees and never touch the host |
| Guest | Debian 13 (default) or Alpine, aarch64. PID 1 is unkernel's `kw-init`, so there is no systemd. Hermes's shell needs bash, which only the Debian image has |
| Boot | About 1 s on an M1 from creating the environment to Hermes's first command, once the image is verified. The guest then stays resident, and a short command costs about 28 ms, the same as on Docker |
| Session state | Hermes's own: the login snapshot, `export`s and `cd` carry from one command to the next, exactly as on Docker or SSH |
| Host access | None by default: no host directory, no inherited environment, no network |
| Workspace | Opt-in, like Docker's in Hermes: `mount_workspace: true` mounts the session's directory at `/work`, read-only. Your home directory, anything above it, and Hermes's own directory are refused |
| Persistence | Off by default, so every environment gets a fresh guest. `persistent_disk: true` gives each task its own 4 GiB disk under the active profile's `sandboxes/unkernel/` directory with a durable `/data/user` |
| Dangerous-command approval | Skipped while the guest can change nothing outside itself, and back on with a writable mount or `network: true` |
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
its mounts and its own script, and write only a writable workspace and its own session's data disk. It
cannot start processes or load addons, and with the network off on Node 25+ it cannot open sockets.
Worker threads, where the kernel and the 9p file server run, inherit all of it. It shuts the guest down
when the plugin's pipe closes, so it never outlives Hermes, and runs `sync` in the guest first when
there is a data disk or a writable mount.

Two SDK limits are handled here rather than passed on. `spawn` carries argv and the environment in
one 64 KiB frame, and Hermes sends every command as `bash -c <script>`, so a script over 48 KiB is
first written to a private file under the guest's `/tmp` (over stdin, which has no such limit) and
run from there; a 1 MB heredoc works, where Docker stops at Linux's 128 KiB per argument. And Node's
permission model refuses `fsync` and `fdatasync` outright, which the SDK's block device needs for
every guest flush, so with a data disk the host preloads `nofsync.mjs` to make them succeed without
syncing, and the plugin fsyncs the image itself once the guest is down.

## Pinned downloads

The plugin records, per unkernel version, the npm package's sha512 integrity and each image's size and
sha256 (`unkernel_backend/assets.py`, `PINS`). It downloads each file once and refuses any that does
not match; a version without recorded hashes does not run. The package is checked when it is unpacked,
an image each time a Hermes process first uses it. After that a boot needs no network.

For a host that should not download anything at run time (an image build, an offline machine),
prepare the files ahead of time and point `assets_dir` at them. The script needs only Python:

```bash
python3 -I unkernel_backend/assets.py fetch --dest /srv/unkernel-assets --distro debian
hermes config set terminal.unkernel_assets_dir /srv/unkernel-assets
```

## Isolation, field-tested

`tests/bench/edge_cases.py` runs adversarial probes through Hermes's own environment factory; the full
list is in [RESULTS.md](tests/bench/RESULTS.md). What holds:

- **The host is out of reach.** A planted canary file is unreadable, a planted secret in Hermes's
  environment appears nowhere in the guest, and with the network off a TCP connect fails.
- **The network is not this machine.** With `network: true` the guest reaches the internet and, like a
  Docker container, your LAN, but never a service listening on the host's `127.0.0.1`.
- **A read-only workspace stays read-only**, also against `sudo mount -o remount,rw` in the guest. In a
  writable one, a guest symlink cannot redirect a write outside it.
- **The Node host is confined.** A probe given the host's exact flags could not read or write a host
  file, start a process or open a socket, from the main thread or a worker.
- **Sessions are separate.** Two guests cannot see each other's files, each host can reach only its own
  data disk, and a disk already in use is refused rather than mounted twice.
- **A runaway guest stays bounded** by `cpus` and `mem_mb`, and a timeout kills the command's whole
  process group.

What I would not rely on:

- **aarch64 only.** x86_64 binaries, Docker images and npm native prebuilds do not run. Static x86_64
  binaries do once `qemu-user` is installed in the guest (needs the network and a data disk).
- **No systemd.** PID 1 is `kw-init`; services and units are not a thing here.
- **The root and `/tmp` live in RAM**, half of `mem_mb` each, so a big install fills them
  (`qemu-user` does: "No space left on device" in a 1 GiB guest). `persistent_disk` moves the root's
  writable layer onto a 4 GiB disk.
- **CPU-bound work is slow**, 8 to 20 times slower than in Docker. Numbers below.
- **No Bot Desktop or browser in the guest.** Those follow the terminal only into a backend with an
  `exec_prefix()` (`supports_streams`), and this one is a `ScriptBackend`.
- **Symlinks cannot be created in a writable workspace** while the host is confined. Node's permission
  model allows `fs.symlink` only with unrestricted read and write, so the guest sees `Input/output
  error`. Symlinks elsewhere in the guest are fine. Set `node_permissions: false` for a workspace
  that needs them (`npm install` bin links, for one).
- **A data disk under the permission model is durable once the guest shuts down**, not at every
  guest flush: Node will not fsync, so the plugin does it after shutdown. A host power cut
  mid-session can lose recent writes; a crash of the guest, Node or Hermes cannot.
- **The trust boundary is unkernel's wasm module and its Node glue**, which is young and unaudited.
  The permission model narrows what a guest that escaped into the Node process could touch, but
  treat this as a throwaway box, not as a hardened sandbox for hostile code. For that, use the
  container or remote backends with an egress allowlist.

## Performance

Measured on a MacBook Air M1 with Node 25: this backend and Hermes's own Docker backend (OrbStack,
`debian:trixie-slim`), both built by Hermes's environment factory at 2 CPUs and 1 GiB, so both
include Hermes's per-command machinery. Seconds; the full table and method are in
[RESULTS.md](tests/bench/RESULTS.md).

| Workload | unkernel | Docker |
|---|---|---|
| Create the environment, then the first command | 1.12 | 0.42 |
| `echo hello` (and any short command) | 0.028 | 0.028 |
| 300 KB on stdin, a 1 MiB write and read, 100k lines of output | 0.03 to 0.04 | 0.03 |
| `grep -rl` over 200 files, 200 processes plus `wait` | 0.10 | 0.03 to 0.04 |
| sha256 of 64 MiB | 0.60 | 0.07 |
| `seq 1 1000000 \| sort -n` | 3.66 | 0.23 |
| 200k-iteration bash loop | 20.7 | 1.05 |
| `apt-get update` and install `jq` (network on) | 19.1 | 3.1 |

Short commands cost the same as on Docker, because the cost is Hermes's own wrapper. Shell work,
file work, pipes and process fan-out stay within about 3x. CPU-bound work is 8 to 20 times slower
under emulation, so keep builds, compilers and benchmarks on Docker or the host.

With a `tools_dir` holding a standalone CPython and wheels (see below), measured on a Ryzen 5 5600X,
Debian guest, 2 CPUs and 2 GiB, Node 26: `python3` starts in under a
second, `import numpy` plus a small sum takes about 6 s, a `sympy.factor` about 2 s, and
`touch /opt/tools/x` fails with `Read-only file system`.

## When this is the wrong backend

The environment description the model always sees says this in short; the bundled skill carries the table.

| The task needs | Use instead | Switch with |
|---|---|---|
| x86_64 binaries, container images, npm native prebuilds | Docker, or the host itself | `hermes config set terminal.backend docker` |
| systemd units, services, `systemctl` | Docker, Modal, Daytona, Vercel Sandbox, SSH | `hermes config set terminal.backend docker` (or `modal`, and so on) |
| Serious CPU: builds, compilers, benchmarks, big test suites | Docker, or the host itself | `hermes config set terminal.backend docker` |
| A cloud sandbox with its own egress policy, or more memory | Modal, Daytona, Vercel Sandbox | `hermes config set terminal.backend modal` (or `daytona`) |
| A long-lived remote box with your own tooling | SSH | `hermes config set terminal.backend ssh` |
| This machine, no sandbox at all | local | `hermes config set terminal.backend local` |

## Configuration

Set these with `hermes plugins config unkernel`, or as `terminal.unkernel_*` keys in `config.yaml`,
or as `UNKERNEL_*` in the environment.

| Key | Default | Effect |
|---|---|---|
| `distro` | `debian` | `debian` (78 MB image) or `alpine` (4 MB, needs a bash in `tools_dir/bin`) |
| `version` | `0.2.0-261127-3b71fa5` | The unkernel release. Only versions whose hashes are recorded in the plugin run |
| `assets_dir` | `""` | Read-only directory of prepared runtime files (`assets.py fetch`), read first and never written |
| `cache_dir` | `""` (active profile's `cache/unkernel`) | Where missing runtime files are downloaded |
| `node_permissions` | `true` | Run the Node host under Node's permission model. Off, the host may read and write anything you can, but a writable workspace can hold symlinks and a data disk is fsynced at every guest flush |
| `mem_mb` | `1024` | Guest memory, at most 4096. Allocations past it are OOM-killed inside the guest |
| `cpus` | `1` | Guest CPUs. More than one boots the SMP kernel built from the bundle's patch |
| `network` | `false` | Guest network. On, the guest reaches the internet and your LAN (never the host's loopback), and dangerous-command approvals stay on |
| `mount_workspace` | `false` | Mount the session's directory at `/work`, read-only |
| `workspace_writable` | `false` | Make that mount writable, which also turns dangerous-command approvals back on |
| `persistent_disk` | `false` | Per-task 4 GiB disk under `sandbox_dir`, with a durable `/data/user` (synced at shutdown; see the limits above) |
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
- No host paths are written outside Hermes's own directory unless you set `workspace_writable`.

## Development

The unit tests need Hermes importable with its dependencies. Hermes runs on its own Python, so make a
venv from that interpreter that also sees Hermes's packages:

```bash
python -m venv --system-site-packages .venv-hermes && .venv-hermes/bin/pip install pytest
# then a .pth file in its site-packages listing ~/.hermes/hermes-agent and Hermes's venv site-packages

.venv-hermes/bin/python -m pytest -q             # host protocol, backend under TransportShell, provider, assets
UNKERNEL_RUN_INTEGRATION=1 UNKERNEL_ASSETS_DIR=/srv/unkernel-assets \
  .venv-hermes/bin/python -m pytest -q tests/test_hermes_integration.py   # a real guest, through Hermes's factory
hermes plugins validate .                        # the catalog admission gate
```

`tests/fake_host.py` speaks host.mjs's protocol but runs programs on this machine, so the unit tests run
Hermes's real `TransportShell` without a guest. The integration tests boot one, under the permission
model, through Hermes's factory and its terminal tool.

`tests/bench/` holds the rest: `measure.py` (this backend against Hermes's Docker backend),
`edge_cases.py` (adversarial probes, exit 1 on any bug), `capability_probes.py` (the "bad at" list) and
`live_use.sh` (real agent sessions with your model, in a throwaway Hermes home).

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
  nofsync.mjs              preload for a confined host with a data disk (Node refuses fsync)
  assets.py                pinned, verified downloads of the package and images (stdlib only)
skills/unkernel-sandbox/   the skill the agent loads on demand
tests/                     unit tests on a fake host, integration tests on a real guest
tests/bench/               measurements, adversarial and capability probes, live sessions, RESULTS.md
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
