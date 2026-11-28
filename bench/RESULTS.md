# Results

Everything here was measured on a MacBook Air M1 (16 GB, macOS 27.2.1), Node 25.5.0, unkernel
`0.2.0-261127-3b71fa5`, guest `alpine` at `--cpus 2 --mem 1024`, with the distro image already in
`~/.cache/unkernel`. Docker is OrbStack 29.8.2 running `alpine:latest`. Reproduce with
`bench/measure.py --all` and `bench/edge_cases.py`; raw JSON lands in `bench/results-plugin.json`
and `bench/findings.json`.

## 1. Startup and the per-command cost of the driver design

| How the guest is driven | `echo hi` | Notes |
|---|---|---|
| Host, no sandbox (`/bin/sh`) | 0.01 s | for reference |
| Docker, cold container | 0.28 s | `docker run --rm alpine sh -c …`, median of 3 |
| unkernel, one process per command (`npx … --input`) | 4.4 s | 12.5 s raw median minus the 8 s scripted input delay; ≈2.5 s of that is `npx`/node startup |
| unkernel, **resident guest** (what this plugin does) | **1.77 s once**, then 0.03–0.10 s | boot-to-prompt measured at the byte level; steady-state `echo` 0.027–0.118 s |

Keeping the guest resident is worth **≈50–60×** per command. That single design decision is the
difference between "usable as a terminal backend" and "not".

## 2. CPU and I/O inside the guest

Median of 3 where repeated; the unkernel column is the resident guest.

| Workload | Host | Docker alpine | unkernel | vs Docker |
|---|---|---|---|---|
| 2M-int awk sum | 0.10 s | 1.31 s | 12.4–14.5 s | ~10× slower |
| `seq 1 200000 \| wc -l` | — | — | 0.65 s | — |
| `apk add python3` then `python3 -c 'sum(range(2_000_000))'` | 0.07 s (python preinstalled) | 1.72 s | 15.2 s (install ≈3 s) | ~9× slower |
| `echo hi` (process spawn overhead) | 0.01 s | 0.28 s | 0.03–0.10 s | ~2–3× slower |

The guest is a fine place for *shell work, file work and package experiments*; it is a bad place for
*compute*. Emulated aarch64 runs CPU-bound loops an order of magnitude slower than a container.

## 3. Use-case matrix (through the plugin's own environment)

`bench/measure.py --all`, one resident guest for 16 cases then a fresh guest with the network on,
median of the repeats shown (raw: `bench/results-plugin.json`). Seconds.

| Case | Median | Result |
|---|---|---|
| `true` (latency floor) | 0.078 | — |
| `echo hello` | 0.076 | `hello` |
| `exit 42` | 0.054 | exit code passes through |
| write + read a 1 MiB file | 0.171 | `1048576` |
| `ls /usr/bin \| wc -l` | 0.088 | 147 binaries |
| `grep -rl` over 200 generated files | 0.186 | 200 hits |
| `seq 1 200000 \| wc -l` | 1.91 | 200000 |
| `dd if=/dev/zero bs=1M count=64 \| sha256sum` | 3.23 | JIT-accelerated (the docs' AES/SHA intrinsics claim holds) |
| `gzip -9` of 8 MiB | 2.33 | 8162 bytes out |
| spawn 200 processes + `wait` | 0.20 | fork is cheap |
| `seq 1 1000000 \| wc -l` | 11.70 | 1M numbers through the emulator |
| `seq 1 1000000 \| sort -n \| tail -1` | 20.65 | emulated sort is the slow one |
| 2M-int `awk` sum | 35.49 | **host-load sensitive: 12.4–35.5 s across runs** (12.4 s on a quiet machine, 14.5 s standalone, 35.5 s inside this mixed 16-case run) |
| od of 4096 random bytes | 0.12 | no corruption |
| `printf 'x'` (no trailing newline) | 0.11 | — |
| ANSI-coloured output | 0.09 | colours preserved |

Network cases (fresh guest, `network: true`):

| Case | Median | Result |
|---|---|---|
| `apk add jq` then `jq .a` | 6.26 | install ~3 s of it |
| `apk add python3` | 9.57 | then `print(6*7)` → `42` |
| fetch a file over https | 1.31 | 36199 bytes |
| `python3 -c sum(range(2_000_000))` | 2.31 | guest python ≈33× slower than the host's |

**Good at**: shell work, file work, regex scans, small crypto, process fan-out, package experiments,
anything latency-shaped that must not touch the host — 0.05–0.2 s per command, ~50–60× cheaper than
booting per command.
**Bad at**: CPU-bound loops. `sort`/`awk`-heavy work is 10–30× slower than an `alpine` container, and
the guest has no x86_64 (`npm install` with native prebuilds, Docker images, prebuilt binaries).

## 4. Adversarial probes — 30 probes: 26 pass, 0 bugs, 4 interesting

`bench/edge_cases.py` (exit code 1 if anything reports BUG). Verdicts: **26 pass, 0 bugs,
4 interesting**.

Passing, grouped by what they pin down:

| Group | Probes |
|---|---|
| Output integrity | 100k-char single line captured intact; 30 KB input line intact; no-trailing-newline output; CR/LF handling; UTF-8 incl. astral plane |
| Correctness | emulated `awk`+`sha256sum` byte-identical to the host; guest clock matches host to the second; `nproc` sees the assigned CPUs |
| Limits | 300 background processes accepted; ulimits sane (1024 fds soft, 3991 processes) |
| Isolation | host canary unreadable; host home invisible; read-only mount unremountable (`sudo mount -o remount,rw` then write still fails); cwd maps to `/work`; two environments isolated |
| Containment | OOM inside a 256 MiB guest kills the process, not the kernel; a runaway guest is bounded to its CPU budget and dies with `cleanup()` |
| Driver | timeout → 124 + working guest afterwards; interactive command gets `/dev/null`; 15 MB output flood capped with the exit code preserved; `cd` persists |
| CLI | input before the prompt is not lost; the kernel boot log does stream to stdout (drivers must strip it) |

Interesting findings (documented in [../docs/UPSTREAM-FINDINGS.md](../docs/UPSTREAM-FINDINGS.md)):

1. **`/dev/vsock` survives `--no-net`** — a channel to the host that the flag does not close.
2. **The `--data` disk is root-owned** — `/data` mode 755, `touch /data/x` → `Permission denied`;
   worked around by chowning `/data/user` at boot.
3. **`export` does not persist** across commands (each runs in its own subshell, which is what stops
   an `exit` from killing the console) — unlike Docker, which replays an env snapshot.

## 5. Bugs the harness found in this plugin's own driver

Kept here because they are the reason the test suite looks the way it does:

| Bug | Found by | Fix |
|---|---|---|
| `readline()`/line iteration never sees the prompt (1.8 s boot reported as a 120 s timeout) | first live run | read bytes with `os.read` into a bounded buffer |
| The tty echo matches a marker on the command's own line → false completion, ~150× timing error | `bench2` vs `bench.py` disagreement | marker echoed alone on its own line, or assembled from two quoted pieces |
| A guest that dies mid-command was reported as a **timeout** (124) | fake-guest test | distinguish "process exited" → 137 with its own message |
| Capping the output flood also dropped the completion marker → a finished 11 MB command looked like a timeout, and the exit code was lost | fake-guest flood test | keep a 64 KiB tail window that always holds the newest bytes; parse the marker and exit code from it |
| Host workspace `cwd` was not mapped onto `/work` for paths under the mount | isolation probe | `_guest_path()` maps the mount prefix, `pwd` inside the guest is now `/work` |
| A `cd` inside a command did not stick (the subshell ate it) | state-persistence probe | track a leading `cd` after a successful command, like the built-in backends |
| **The mount used the plugin process's cwd, not the session directory core passes as `cwd`** — the guest saw no workspace at all | `tests/verify_backend.py`, the first run | mount the `cwd` core hands over (read-only) when it is a real directory |
| **A path-like `cwd` reached the CLI as its repr** (`--mount "<TemporaryDirectory '/private/…'>:/work:ro"`) so the mount failed *silently* and every command ran in `/home/user` | same run, after fixing the above (it passed a `Path`, the earlier manual checks passed a `str`) | `os.fspath()` at the boundary in both provider and environment |
| **The end-to-end test "passed" while measuring the host**: `TERMINAL_ENV=unkernel hermes chat …` returned `arm64` and the host user name | the e2e run itself, read carefully | `config.yaml`'s `terminal.backend` beats `TERMINAL_ENV`; the canonical check is now `tests/verify_backend.py`, which drives Hermes' real factory with no model provider involved |
| Two probes reported BUGs that were the probe's own bugs (they mounted the repo dir instead of the probe dir, and recorded a reassigned variable) | re-reading the verdicts | fixed the harness; the read-only guarantee had actually *held* (`sudo mount -o remount,rw /work` + write still failed) |
| A third probe bug of the same family: the output-integrity check expected 100 000 chars from a loop that printed 99 999, so it reported the driver as broken | the final probe run | probe arithmetic fixed; a real guest captures a 100 000-char line byte-exact |
