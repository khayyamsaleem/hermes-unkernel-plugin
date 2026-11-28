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

`bench/measure.py --all`, resident guest, one pass per case (median where repeated):

| Case | Time | Result |
|---|---|---|
| `true` (latency floor) | see `results-plugin.json` | — |
| file write + read 1 MiB | — | — |
| grep over 200 generated files | — | — |
| `seq 1 1000000 \| sort -n \| tail -1` | — | — |
| sha256 of 64 MiB of zeros | — | — |
| gzip 8 MiB | — | — |
| spawn 200 processes | — | — |
| 1M-line output (cap check) | — | truncated at 8 MiB, exit code preserved |
| network cases (`apk add`, https fetch, python3) | — | only with `network: true` |

*(This table is filled from `bench/results-plugin.json`; the numbers above in §1–§2 are the ones the
README quotes.)*

## 4. Adversarial probes — 28 probes, 0 bugs, 3 interesting

`bench/edge_cases.py` (exit code 1 if anything reports BUG). Verdicts: **25 pass, 0 bugs,
3 interesting**.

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
