# Results

Measured 2026-12-25 on a MacBook Air M1 (16 GB, macOS 27.2) with Node 25.5.0 and unkernel
`0.2.0-261127-3b71fa5`, plugin 0.2.0 (the SDK `ScriptBackend`). The unkernel guest is Debian 13 at
2 CPUs and 1 GiB. The comparison is Hermes's own Docker backend on OrbStack 29.10.2 with
`debian:trixie-slim` (the same Debian 13, natively aarch64) at the same 2 CPUs and 1 GiB, no host
mount, nothing kept.

Both sides are built by `terminal_backends.backends._create_environment`, the factory the terminal
tool calls, so every number includes the machinery a session really runs: Hermes's login snapshot,
the cwd and environment it carries between commands, its timeout handling and its output capture.
Only the sandbox underneath differs. Seconds, median of the repeats in `measure.py`.

Reproduce with `tests/bench/measure.py --net`, `tests/bench/edge_cases.py`, `tests/bench/capability_probes.py
[--network] [--disk]` and `tests/bench/live_use.sh`. Each writes its raw JSON next to it
(`results-plugin.json`, `findings.json`, `capabilities-debian*.json`; gitignored).

The 0.1 numbers this file used to carry came from a console-driven plugin on the Alpine image, a
different distro and a different `awk` (BusyBox), so they are not a baseline for the table below.

## 1. Startup and per-command cost

| | unkernel | Docker |
|---|---|---|
| Create the environment (boot, plus Hermes's login snapshot) | 0.977 | 0.395 |
| Create + first command | 1.12 | 0.419 |
| `true`, the latency floor | 0.028 | 0.026 |
| Cleanup | 0.023 | 0.000 (Hermes stops the container in the background) |

Per command the backends are level: a command costs the same 26 to 31 ms on both, because that is
Hermes's own wrapper (snapshot, cwd capture) plus one process start. A guest is up in about a second,
and stays resident for the session.

## 2. Use-case matrix

| Case | unkernel | Docker | ratio | Result (identical on both) |
|---|---|---|---|---|
| `echo hello` | 0.028 | 0.028 | 1.0x | hello |
| `exit 42` | 0.015 | 0.027 | 0.6x | rc 42 |
| exported variable and cwd from the previous command | 0.028 | 0.031 | 0.9x | kept:/tmp |
| 300 KB on stdin through `wc -c` | 0.034 | 0.029 | 1.2x | 300000 |
| write then read 1 MiB | 0.041 | 0.030 | 1.4x | 1048576 |
| print 100k lines (590 KB captured) | 0.043 | 0.028 | 1.5x | 100000 |
| `seq 1 200000 \| wc -l` | 0.069 | 0.027 | 2.6x | 200000 |
| `grep -rl` over 200 files | 0.098 | 0.031 | 3.2x | 200 |
| spawn 200 processes and `wait` | 0.103 | 0.038 | 2.7x | done |
| `gzip -9` of 8 MiB | 0.257 | 0.071 | 3.6x | 8162 |
| sha256 of 64 MiB | 0.601 | 0.072 | 8.3x | 3b6a07d0d404fab4 |
| 2M-iteration `awk` sum | 1.01 | 0.116 | 8.7x | 1999999000000 |
| `seq 1 1000000 \| sort -n \| tail -1` | 3.66 | 0.234 | 15.6x | 1000000 |
| 200k-iteration bash loop | 20.70 | 1.05 | 19.7x | 19999900000 |
| `sleep 30` at `timeout=2` | 2.09 | 2.08 | 1.0x | rc 124, `[Command timed out after 2s]` |
| first command after that timeout | 0.063 | 0.058 | 1.1x | still-here |

With the network on (a fresh environment each side):

| Case | unkernel | Docker | Result |
|---|---|---|---|
| `apt-get update`, install `jq`, use it | 19.06 | 3.10 | `42` on both |
| fetch `https://deb.debian.org/debian/` with curl | 0.61 | 3.54 | `200 6222` on both; the Docker number includes installing curl, which the slim image lacks |

So: anything latency-shaped (shell and file work, pipes, `grep`, process fan-out, stdin, output
capture, timeouts) costs the same as Docker or at most about 3x. CPU-bound work is where emulation
shows: 8 to 9x for `awk` and `sha256sum`, 16x for `sort`, 20x for an interpreted bash loop, and
`apt-get` is about 6x. Keep builds and benchmarks on Docker or the host.

## 3. Adversarial probes: 39 run, 34 pass, 5 interesting, 0 bugs

`tests/bench/edge_cases.py` exits 1 if any probe reports a bug.

| Group | What holds |
|---|---|
| Output | a 100k-char line captured byte-exact; a 30 KB input line; 200 KB and 1 MB heredoc commands (1.9 s and 22.4 s); no-trailing-newline output; CR/LF untouched; UTF-8 through the astral plane; binary through `od` |
| Emulation | `awk ... \| sha256sum` identical to the host; the guest clock matches to the second; `nproc` and `/proc/cpuinfo` show the 2 CPUs given |
| Limits | 300 concurrent background processes |
| Isolation | a host canary unreadable, no host env (a planted `sk-...` canary absent from the guest's environment and from every `/proc/*/environ`), no network; the read-only workspace survives `touch` and `sudo mount -o remount,rw`; the cwd maps to `/work`; a guest symlink in a writable workspace cannot redirect a write outside it; two environments cannot see each other |
| Host confinement | the Node host runs under `--permission`; a probe script given its exact flags could not read a host file, write one, spawn a process or open a socket, in the main thread or a worker |
| Containment | four busy loops in a 2-CPU guest held the Node host at 212% CPU; `cleanup()` ends the host |
| Sessions | a timeout returns 124 in 3.06 s and leaves no `sleep` behind (the whole process group is killed); a `read` gets EOF at once and commands have no tty; a 15 MB flood is capped while draining (50,000 chars kept, in 0.29 s); cwd and exports carry; `exit` does not end the session; `terminal(background=true)` runs beside foreground commands and `kill_process` stops it in the guest; a guest killed with `kill -9` is replaced on the next command in 0.6 s with `environment_recreated` set; a data disk survives a restart |

The five interesting ones:

1. **Symlinks cannot be created in a writable workspace** while the host is confined. Node's
   permission model allows `fs.symlink` only with unrestricted read and write, so the guest sees
   `Input/output error`. Symlinks elsewhere in the guest work; `node_permissions: false` lifts it.
2. **`/dev/vsock` is open to guest code with the network off.** It is how commands arrive (the SDK's
   `kwtty`), and nothing else on the host listens on it.
3. **OOM is contained but not always reported cleanly.** Allocating past a 256 MiB guest got a plain
   `Killed` (rc 137) in one run and hit the 180 s timeout in another, the guest alive both times.
4. **Shell functions and aliases do not carry between commands.** That is Hermes's snapshot, which
   records the environment and cwd; its Docker backend drops them too.
5. **Guest ulimits** are 3991 processes and 1024 soft / 4096 hard open files.

## 4. Capability probes: the "bad at" list, tested

`tests/bench/capability_probes.py`, Debian guest, network on.

| Capability | Root in RAM (default) | With a data disk (`--disk`) |
|---|---|---|
| Writable root | 495 MB overlay (half of `mem_mb`) | 4.0 GB overlay on the disk |
| `systemd`, `systemctl` | absent; PID 1 is `kw-init` | same |
| cgroup v2 | mounted, `pids` controller only; `mkdir` works as the guest's root | same |
| shell background job outlives its command | yes | yes |
| x86_64 via qemu-user | `apt-get install qemu-user` fails: "No space left on device" | a static x86_64 busybox prints `x86_64` |
| `python3` in the image | none (use `tools_dir`) | none |

The disk-space row was a surprise: the guest's root and `/tmp` are RAM-backed at half of `mem_mb`
each, so a large install (qemu-user unpacks an emulator for every architecture) fills them. A data
disk moves the root's writable layer onto its 4 GiB.

Services stay out of reach. There is no service manager, PID 1 belongs to unkernel, and the only
cgroup controller is `pids`, so even a manager brought in by hand would have nothing to manage with.

## 5. Real sessions through Hermes

`tests/bench/live_use.sh` seeds a throwaway Hermes home from the active profile, installs the plugin
there as Hermes would, and asks a real model (here `deepseek-v4.1-flash-1017`) to do work, checking each
answer for what only the guest would print. All checks passed in both runs of the final code:

| Session | Checks | Time |
|---|---|---|
| doctor | runtime, pinned hashes, confinement rows | |
| identity | `write_file`, `read_file` and the terminal all land in the guest (`aarch64`, `user`, Debian) | 17 s |
| session | cwd and exports carry, a background job finishes, a 5 s timeout fires, the guest survives | 21 s |
| workspace | `hermes chat --in DIR` with `mount_workspace: true`: files readable at `/work`, append refused, host file unchanged | 6 s |
| routing | the model reports no systemd and no x86_64, and names a backend that has them | 16 s |
| code | `execute_code` with numpy and sympy from a `tools_dir` | 33 s |
| cleanup | no guest host left once the gateway stops | |

Times are from the second run and are mostly the model's. In the first run the identity and session
prompts took 379 s and 320 s; that did not reproduce, and its logs were gone, so the cause is unknown.

The home is not a profile on purpose: a multiplexed gateway (the Desktop app's) serves every profile with
the plugins it loaded at startup, so a new profile's sessions would test whatever version the default
profile has installed.

## 6. Bugs these probes found in the plugin

Every one is fixed, with a test that fails without the fix.

| Bug | Found by | Fix |
|---|---|---|
| A data disk never mounted while the host was confined: Node refuses `fsync`/`fdatasync`, and the SDK's block device answers every guest flush with `fdatasync` (`EXT4-fs (wdb): I/O error while writing superblock`) | the persistent-disk probe | `nofsync.mjs`, preloaded into every thread only with a data disk; the plugin fsyncs the image after shutdown |
| Writes to the data disk were lost at cleanup | the same probe, once the disk mounted | the SDK's `stop()` does not tell the guest, so the host runs `sync` in it first |
| A command over about 64 KiB failed (`the OPEN frame would be 121141 bytes`) | the long-command probe | scripts over 48 KiB are staged as a private file in the guest; 1 MB works (Docker stops at 128 KiB) |
| In a multiplexed gateway every profile ran whichever plugin version the process imported first | the first `live_use.sh` run: a new profile's sessions booted the old 0.1 code from the default profile | the shim imports its package relatively, so each profile's copy is its own module (Hermes already namespaces directory plugins per profile) |
| A timed-out command left its children running in the guest | the timeout probe on Debian | dash rejects `kill -KILL -- -PGID`; the host uses `kill -9 -PGID`, which both images' `/bin/sh` accept |
| The workspace was never mounted for a project under `/Users` or `/home`: Hermes hands a container backend its default directory instead | `live_use.sh` | the provider asks Hermes for the session's directory (`ctx.session_cwd()`), and declares the mount the way Docker's backend does |
| With the network on, the guest could reach every service on the host's `127.0.0.1` | security review | the SDK's `hostLoopback` is off; an integration test listens on the host and sees no connection |
| A confined host could read and write every session's data disk | security review | the allowlist names this session's disk, not the directory |
| Two sessions could mount one data disk, or ids like `a:b` and `a_b` share one | security review | a lock per disk, and a hash in any changed name |
| A workspace could have been the user's whole home, `~/.ssh` and Hermes's `.env` included | security review | mounting is opt-in, and those directories are refused |
| A workspace under a symlinked path (macOS `/var`) read as empty | integration test | the permission model checks resolved paths, so every allowlisted path is a realpath |

The 0.1 console driver's own bugs (prompt detection, tty echo, the 2046-byte console line) went away
with the console: 0.2 never types into it.
