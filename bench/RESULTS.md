# Results

Measured on a MacBook Air M1 (16 GB, macOS 27.2.1) with Node 25.5.0, unkernel `0.2.0-261127-3b71fa5`,
guest `alpine` at `--cpus 2 --mem 1024`, distro image already in `~/.cache/unkernel`. Docker is
OrbStack 29.8.2 running `alpine:latest`. Reproduce with `bench/measure.py --all`,
`bench/edge_cases.py` and `bench/capability_probes.py`; raw JSON lands in `bench/results-plugin.json`,
`bench/findings.json` and `bench/capabilities-*.json`.

## 1. Startup, and what the driver design costs per command

| How the guest is driven | `echo hi` | Notes |
|---|---|---|
| Host, no sandbox (`/bin/sh`) | 0.01 s | for reference |
| Docker, cold container | 0.28 s | `docker run --rm alpine sh -c ...`, median of 3 |
| unkernel, one process per command (`npx ... --input`) | 4.4 s | 12.5 s raw median minus the 8 s scripted input delay; about 2.5 s of that is `npx` and node startup |
| unkernel, resident guest (what this plugin does) | 1.77 s once, then 0.03 to 0.10 s | boot-to-prompt measured at the byte level; steady-state `echo` 0.027 to 0.118 s |

Keeping the guest resident is worth 50 to 60 times the per-command cost of booting one per command.
That is the whole difference between something usable as a terminal backend and something you would
turn off after a day.

## 2. CPU and I/O inside the guest

Median of 3 where repeated. The unkernel column is the resident guest.

| Workload | Host | Docker alpine | unkernel | vs Docker |
|---|---|---|---|---|
| 2M-int awk sum | 0.10 s | 1.31 s | 12.4 to 14.5 s | ~10x slower |
| `seq 1 200000 \| wc -l` | | | 0.65 s | |
| `apk add python3` then `python3 -c 'sum(range(2_000_000))'` | 0.07 s (python preinstalled) | 1.72 s | 15.2 s (install about 3 s) | ~9x slower |
| `echo hi` (process spawn overhead) | 0.01 s | 0.28 s | 0.03 to 0.10 s | ~2 to 3x slower |

The guest is a good place for shell work, file work and package experiments. It is a bad place for
compute: emulated aarch64 runs CPU-bound loops an order of magnitude slower than a container does.

## 3. Use-case matrix

`bench/measure.py --all` drives the plugin's own environment: one resident guest for 16 cases, then a
fresh guest with the network on. Median of the repeats shown; raw data in `bench/results-plugin.json`.
Seconds.

| Case | Median | Result |
|---|---|---|
| `true` (latency floor) | 0.078 | |
| `echo hello` | 0.076 | `hello` |
| `exit 42` | 0.054 | exit code passes through |
| write then read a 1 MiB file | 0.171 | `1048576` |
| `ls /usr/bin \| wc -l` | 0.088 | 147 binaries |
| `grep -rl` over 200 generated files | 0.186 | 200 hits |
| `seq 1 200000 \| wc -l` | 1.91 | 200000 |
| `dd if=/dev/zero bs=1M count=64 \| sha256sum` | 3.23 | JIT-accelerated, so the docs' AES/SHA intrinsics claim holds up |
| `gzip -9` of 8 MiB | 2.33 | 8162 bytes out |
| spawn 200 processes and `wait` | 0.20 | fork is cheap |
| `seq 1 1000000 \| wc -l` | 11.70 | 1M numbers through the emulator |
| `seq 1 1000000 \| sort -n \| tail -1` | 20.65 | emulated sort is the slow one |
| 2M-int `awk` sum | 35.49 | host-load sensitive, 12.4 s on a quiet machine, 14.5 s standalone, 35.5 s inside this mixed 16-case run |
| od of 4096 random bytes | 0.12 | no corruption |
| `printf 'x'` (no trailing newline) | 0.11 | |
| ANSI-coloured output | 0.09 | colours preserved |

Network cases, on a fresh guest with `network: true`:

| Case | Median | Result |
|---|---|---|
| `apk add jq` then `jq .a` | 6.26 | install is about 3 s of that |
| `apk add python3` | 9.57 | then `print(6*7)` gives `42` |
| fetch a file over https | 1.31 | 36199 bytes |
| `python3 -c sum(range(2_000_000))` | 2.31 | guest python is about 33x slower than the host's |

So: good at shell work, file work, regex scans, small crypto, process fan-out and package
experiments, meaning anything latency-shaped that must not touch the host, at 0.05 to 0.2 s per
command. Bad at CPU-bound loops, where `sort` and `awk`-heavy work runs 10 to 30 times slower than an
`alpine` container, and bad at anything x86_64.

## 4. Adversarial probes: 30 run, 25 pass, 5 interesting, 0 bugs

`bench/edge_cases.py` exits 1 if anything reports a bug, so it can gate CI. What passed, grouped by
what each probe pins down:

| Group | Probes |
|---|---|
| Output integrity | a 100k-char single line captured intact; a 30 KB input line intact; no-trailing-newline output; CR/LF handling; UTF-8 including the astral plane |
| Correctness | emulated `awk` and `sha256sum` byte-identical to the host; guest clock matches the host to the second; `nproc` sees the assigned CPUs |
| Limits | 300 background processes accepted |
| Isolation | host canary unreadable; host home invisible; read-only mount unremountable (`sudo mount -o remount,rw` then a write still fails); cwd maps to `/work`; two environments isolated |
| Containment | a runaway guest stays within its CPU budget and dies with `cleanup()` |
| Driver | timeout gives 124 with a working guest afterwards; an interactive command gets `/dev/null`; a 15 MB output flood is capped with the exit code preserved; `cd` persists |
| CLI | input before the prompt is not lost; the kernel boot log does stream to stdout, so a driver has to strip it |

The five interesting ones, all written up in [../docs/UPSTREAM-FINDINGS.md](../docs/UPSTREAM-FINDINGS.md):

1. `/dev/vsock` survives `--no-net`, which is a channel to the host the flag does not close.
2. The `--data` disk is root-owned, so `touch /data/x` fails; worked around by chowning `/data/user`
   at boot.
3. `export` does not persist across commands, because each runs in its own subshell.
4. Guest ulimits differ from the host's: 3991 processes, and file descriptors at 1024 soft against
   4096 hard. Sane, but not the host's numbers, so anything sizing itself against `ulimit -n` should
   read it inside the guest rather than assume.
5. OOM containment is real but does not always report cleanly. The probe allocates past the 256 MiB
   cap (`awk` over 40M array entries) and expects the process to be killed with the guest left alive.
   In the latest run the command instead hit the probe's timeout (`exit=124`) with the guest still
   alive and load rising from 11.8 to 19.2, where an earlier run reported a plain `Killed`. Either
   way the kernel does not panic and the host stays intact, but "OOM-killed" is not a message you can
   depend on seeing.

## 5. Bugs the harness found in this plugin's own driver

Kept here because they explain why the test suite looks the way it does.

| Bug | Found by | Fix |
|---|---|---|
| `readline()` and line iteration never see the prompt, so a 1.8 s boot was reported as a 120 s timeout | the first live run | read bytes with `os.read` into a bounded buffer |
| The tty echo matches a marker on the command's own line, giving a false completion and a 150x timing error | `bench2` disagreeing with `bench.py` | put the marker on its own line, or assemble it from two quoted pieces |
| A guest that died mid-command was reported as a timeout (124) | the fake-guest test | distinguish "process exited" and report 137 with its own message |
| Capping an output flood also dropped the completion marker, so a finished 11 MB command looked like a timeout and lost its exit code | the fake-guest flood test | keep a 64 KiB tail window that always holds the newest bytes and parse the marker from it |
| The host workspace `cwd` was not mapped onto `/work` | the isolation probe | `_guest_path()` maps the mount prefix, so `pwd` inside the guest is now `/work` |
| A `cd` inside a command did not stick, because the subshell ate it | the state-persistence probe | track a leading `cd` after a successful command, the way the built-in backends do |
| The mount used the plugin process's cwd instead of the session directory core passes as `cwd`, so the guest saw no workspace | `tests/verify_backend.py`, first run | mount the `cwd` core hands over, read-only, when it is a real directory |
| A path-like `cwd` reached the CLI as its repr (`--mount "<TemporaryDirectory '/private/...'>:/work:ro"`), so the mount failed silently and every command ran in `/home/user` | the same run, after the fix above, because it passed a `Path` where the manual checks had passed a `str` | `os.fspath()` at the boundary, in both provider and environment |
| The end-to-end test "passed" while measuring the host: `TERMINAL_ENV=unkernel hermes chat ...` returned `arm64` and the host user name | reading the e2e output carefully | `config.yaml`'s `terminal.backend` beats `TERMINAL_ENV`. The canonical check is now `tests/verify_backend.py`, which drives Hermes' real factory with no model provider involved |
| Two probes reported bugs that were the probes' own (they mounted the repo directory instead of the probe directory, and recorded a reassigned variable) | re-reading the verdicts | fixed the harness. The read-only guarantee had actually held |
| A third probe bug of the same family: the output-integrity check expected 100 000 chars from a loop that printed 99 999, so it blamed the driver | the final probe run | fixed the probe arithmetic; a real guest captures a 100 000-char line byte-exact |

## 6. Capability probes: the "bad at" list, tested

`bench/capability_probes.py` checks the claims instead of restating them. Per distro, one resident
guest each, Alpine with the network on.

| Capability | Alpine | Debian 13 |
|---|---|---|
| `systemd` or `systemctl` binary | absent | absent |
| Unit files in `/usr/lib/systemd/system` | 0 | 10, left by other packages |
| PID 1 | `init` | `kw-init` |
| cgroup v2 | mounted, controllers: `pids` only | mounted, controllers: `pids` only |
| `mkdir /sys/fs/cgroup/probe` | `Permission denied` | `Permission denied` |
| `systemd --user` | no binary to run | no binary to run |
| shell background job outlives its command | yes | yes |
| x86_64 binary through `qemu-user` | static binaries run once the emulator is installed | not tested, network off |

The x86_64 column is the one that moved. qemu-user lives in Alpine's `community` repo, which the
image does not enable, so a plain `apk add qemu-x86_64` reports "no such package". Pass that repo for
the one transaction and a static x86_64 binary runs:

```
$ sudo -n apk add --no-cache --repository=https://dl-cdn.alpinelinux.org/alpine/v3.24/community qemu-x86_64
(1/1) Installing qemu-x86_64 (11.0.3-r0)
$ qemu-x86_64 ./busybox.static uname -m
x86_64                                                             # exit 0
```

The console user is uid 1000, so the elevation is needed in the guest (it is passwordless there). The
repo flag is per-transaction, which also keeps the probe from writing to the guest's
`/etc/apk/repositories`.

Two things worth knowing about it. The guest kernel already registers a foreign-arch binfmt handler
pointing at its own `/etc/kw-qemu`, so running such a binary directly can work too, though it was
inconsistent across runs: the first attempt printed a musl hint about `/usr/gnemul/qemu-x86_64` and
pulled musl, gcompat, libgcc and libstdc++ in on its own, and the next attempt returned exit 0 with
the right output. And this is a static-binary trick only. Anything dynamically linked still needs
x86_64 libraries, which the guest does not have.

Two conclusions about the rest. Services are out for good, and not for a reason a package install
fixes: the manager is missing, PID 1 belongs to unkernel, and cgroup v2 is effectively read-only, so
even a statically built systemd would have nowhere to put its slices. And a shell background job
really does survive its command, though Hermes' `terminal(background=true)` is a separate matter
since it wants process handles this environment cannot hand back.
