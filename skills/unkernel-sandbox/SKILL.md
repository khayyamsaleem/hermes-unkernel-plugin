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
- You want a throwaway environment you can afford to lose. A guest is ready in about 1.5 s and
  nothing survives unless `persistent_disk` is on.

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

No service manager. The Debian image ships neither `systemd` nor `systemctl`, PID 1
belongs to unkernel, and cgroup v2 has only the `pids` controller. Installing packages will not
change that.

No x86_64. The guest emulates aarch64 only, so prebuilt x86_64 binaries, container images and npm
packages with native prebuilds do not run. A statically linked x86_64 binary does once `qemu-user` is
installed in the guest with apt, which needs the network on.

No Bot Desktop or computer-use inside the guest. Those features follow backends that expose streams.

## How to work in it

- Work in `/tmp` or `/home/user`, or in `/data/user` if the persistent disk is on. If the user has
  turned `mount_workspace` on, their project is at `/work`, normally read-only: read it there and
  write elsewhere. If they mean a local project and `/work` does not exist, say that it is not mounted.
- `cd` and `export` carry from one command to the next (shell functions and aliases do not), and
  `terminal(background=true)` works: the job runs in the guest for as long as the guest lives.
- Installing packages needs the network on, and commands run as `user` (uid 1000), so installs
  need elevated privileges inside the guest: Alpine's `apk` and Debian's `apt-get` both work that way,
  and the elevation is passwordless. That root is the guest's, never the host's.
- A command that hangs is killed at its timeout, with its child processes; the guest, its files and
  background jobs stay. If the guest itself dies, the next command boots a fresh one and says so.
- Long commands are fine: a heredoc of a megabyte works.
- Creating a symlink inside a writable `/work` fails with `Input/output error` while the host is
  confined (Node's permission model); elsewhere in the guest symlinks work. Build in `/tmp` or
  `/home/user` and copy results into `/work`.
- CPU-bound work runs about 10 to 20 times slower than in a container: shell loops and `sort` feel
  it most, while `grep`, `sha256sum`, `gzip`, file work and process fan-out stay quick.
- Hermes's terminal needs bash, so use the Debian image (the default); Alpine has none.
