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

This plugin (`terminal.backend: unkernel`) puts the `terminal`, file and `execute_code` tools
inside a Linux guest booted by [unkernel](https://unkernel.dev) — a real Linux kernel compiled to
WebAssembly, emulated **aarch64** user space, running as an unprivileged Node process on this
machine. No Docker daemon, no VM, no cloud account.

## When to reach for it

- A script, package or binary you do not trust and do not want on the host.
- The host has no container runtime available.
- You want an arm64 Linux box (cross-arch checks, arm64 builds, `apk`/`apt` experiments).
- A reproducible, throwaway environment: boot takes ~1.8 s and nothing survives unless
  `persistent_disk` is on.

## When NOT to

- **x86_64 payloads.** prebuilt binaries, Docker images, npm native prebuilds and Electron apps
  will not run: the guest emulates aarch64 only. Switch backends (`terminal.backend: local` or
  `docker`) for those.
- **No systemd.** PID 1 is unkernel's `kw-init`; `systemctl`, services and units do not exist.
- **CPU-heavy work.** Emulated CPU is roughly 10× slower than a container and ~100× slower than
  this machine. Benchmarking, compilers and long test suites belong on the host.
- **Anything needing the network** unless it is enabled (`unkernel plugin config` →
  `network: true`). Off by default, and with it on the guest can also reach the host's loopback.

## How to work in it

- The workspace is mounted at `/work` **read-only**. Read files there; write to `/tmp`,
  `$HOME` (`/home/user`) or `/data/user` (persistent when enabled).
- `cd` persists between commands; `export` does not (each command runs in its own subshell so
  `exit` cannot kill the console) — write a file or use `VAR=value cmd`.
- Installing packages needs the network on: `apk add --no-cache <pkg>` (alpine) or
  `apt-get install -y <pkg>` (debian).
- The guest user is `user` (uid 1000). It can elevate to root *inside the guest* without a password —
  that root is the guest's, never the host's.
- A command that hangs is killed at the per-command timeout, and the guest is restarted; the next
  command transparently boots a fresh one.
- Output floods are capped at 8 MiB with a `[output truncated at 8 MiB]` marker.
