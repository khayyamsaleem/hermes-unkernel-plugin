---
name: unkernel-sandbox
description: Use when a command must run off this machine without Docker.
version: 1.0.0
author: khayyamsaleem
license: MIT
metadata:
  hermes:
    tags: [sandbox, terminal-backend, unkernel, aarch64, wasm]
---

# Running work in the unkernel guest

With `terminal.backend: unkernel`, the `terminal`, file and `execute_code` tools run inside a Linux
guest booted by [unkernel](https://unkernel.dev): a real Linux kernel compiled to WebAssembly with
emulated aarch64 user space, running here as an unprivileged Node process. There is no Docker daemon,
no VM and no cloud account.

## When to reach for it

- A script, package or binary you would rather not run on the host.
- The host has no container runtime available.
- You want an arm64 Linux box for a moment: cross-architecture checks, arm64 builds, `apk` or `apt`
  experiments.
- You want a throwaway environment you can afford to lose. Boot takes about 1.8 s and nothing
  survives unless `persistent_disk` is on.

## When not to use it, and where to send the work instead

If the environment description in your prompt says you are in an unkernel guest and the task needs any
row below, say so and let the user switch backends rather than improvising a workaround:

| The task needs | Better backend | Switch with |
|---|---|---|
| x86_64 binaries, container images, npm native prebuilds | Docker, or the host itself | `hermes config set terminal.backend docker` |
| systemd units, services, `systemctl` | Docker, Modal, Daytona, Vercel Sandbox, SSH | `hermes config set terminal.backend docker` (or `modal`, and so on) |
| Serious CPU: builds, compilers, benchmarks, big test suites | Docker, or the host itself | `hermes config set terminal.backend docker` |
| A cloud sandbox with its own egress policy, or more memory | Modal, Daytona, Vercel Sandbox | `hermes config set terminal.backend modal` (or `daytona`) |
| A long-lived remote box with your own tooling | SSH | `hermes config set terminal.backend ssh` |
| Just this machine, no sandbox | local | `hermes config set terminal.backend local` |

The plugin's README has the details.

## What the guest cannot do

No service manager. Neither the Alpine nor the Debian image ships `systemd` or `systemctl`, PID 1
belongs to unkernel, and cgroup v2 is mounted with only the `pids` controller and no write access.
Unit management is unavailable, and installing packages will not change that.

No x86_64, by default. The guest emulates aarch64 only, so prebuilt x86_64 binaries, container images
and npm packages with native prebuilds do not run. There is one escape hatch: a statically linked
x86_64 binary can be run after installing an emulator in the guest (`qemu-x86_64` from Alpine's
community repo, which needs the network), and anything dynamically linked still needs x86_64
libraries that are not there.

No Bot Desktop or computer-use inside the guest. Those features follow backends that expose streams.

## How to work in it

- The workspace is mounted at `/work` read-only. Read from there, and write to `/tmp`, `/home/user`,
  or `/data/user` if the persistent disk is on.
- A mount is how a binary gets in. `--mount DIR:GUEST[:ro]` is fixed at boot, and a prebuilt aarch64
  payload skips the guest's slowest steps: a toolchain install is about ten minutes at emulated speed
  and the first Go build another fifteen. Build for `linux/arm64` against the guest's distro, or link
  statically, since a newer glibc's symbol versions can fail on trixie. Keep `:ro` on a source tree;
  without it the guest writes straight into that host directory.
- `cd` and `export` carry from one command to the next, as on any other backend, and
  `terminal(background=true)` works: the job runs in the guest for as long as the guest lives.
- Installing packages needs the network on, and commands run as `user` (uid 1000), so installs
  need elevated privileges inside the guest: Alpine's `apk` and Debian's `apt-get` both work that way,
  and the elevation is passwordless. That root is the guest's, never the host's.
- A command that hangs is killed at its timeout, with its child processes; the guest, its files and
  background jobs stay. If the guest itself dies, the next command boots a fresh one and says so.
- Hermes's terminal needs bash, so use the Debian image (the default); Alpine has none.
