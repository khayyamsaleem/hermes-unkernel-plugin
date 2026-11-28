#!/usr/bin/env python3
"""Use-case matrix for the unkernel Hermes backend.

Drives the plugin's own environment object (not the raw CLI) through the cases a Hermes session
actually produces, and prints wall-clock per case with the guest resident. Compare against
`--repeat` on a laptop where Docker is also available (`bench/RESULTS.md` has the reference table).

    python bench/measure.py            # core matrix
    python bench/measure.py --all      # + network cases (apk install, fetch)
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import _bootstrap  # noqa: E402

_bootstrap.load()

from unkernel_backend.provider import DEFAULT_VERSION, UnkernelProvider  # noqa: E402


def env_for(provider: UnkernelProvider, **overrides):
    cfg = {"distro": "alpine", "version": DEFAULT_VERSION, "mem_mb": 1024, "cpus": 2}
    cfg.update(overrides)
    provider._get_config = lambda key, default=None, _c=cfg: _c.get(key, default)
    return provider.create_environment(cwd="/home/user", timeout=180, task_id="bench")


CASES = [
    # name, command, iterations
    ("noop `true`", "true", 5),
    ("echo", "echo hello", 3),
    ("exit code 42", "exit 42", 1),
    ("file write+read 1 MiB", "dd if=/dev/zero of=/tmp/f bs=1024 count=1024 2>/dev/null; "
                              "wc -c < /tmp/f; rm -f /tmp/f", 3),
    ("list /usr/bin", "ls /usr/bin | wc -l", 3),
    ("grep 10k files", "mkdir -p /tmp/d; for i in $(seq 1 200); do echo \"needle$i\" > /tmp/d/f$i; done; "
                       "grep -rl needle /tmp/d | wc -l", 2),
    ("shell loop 200k lines", "seq 1 200000 | wc -l", 2),
    ("sort 1M numbers", "seq 1 1000000 | sort -n | tail -1", 2),
    ("sha256 of 64 MiB", "dd if=/dev/zero bs=1M count=64 2>/dev/null | sha256sum | cut -c1-16", 2),
    ("awk 2M-int sum", "awk 'BEGIN{for(i=0;i<2000000;i++)s+=i; print s}'", 2),
    ("gzip 8 MiB", "dd if=/dev/zero bs=1M count=8 2>/dev/null | gzip -9 | wc -c", 2),
    ("spawn 200 processes", "i=0; while [ $i -lt 200 ]; do (true) & i=$((i+1)); done; wait; echo done", 2),
    ("huge output (1M lines)", "seq 1 1000000 | wc -l", 2),
    ("binary-ish output", "head -c 4096 /dev/urandom | od -An -tx1 | head -3 | tr -d '\\n' | wc -c", 2),
    ("no trailing newline", "printf 'x'", 2),
    ("ANSI colours", "printf '\\033[31mred\\033[0m\\n'", 2),
]

NET_CASES = [
    ("apk install jq + use it", "apk add --no-cache jq >/dev/null 2>&1; echo '{\"a\":42}' | jq .a", 1),
    ("apk install python3", "apk add --no-cache python3 >/dev/null 2>&1; python3 -c 'print(6*7)'", 1),
    ("fetch a file over https", "wget -q -O /tmp/p https://raw.githubusercontent.com/pithings/unkernel/main/README.md"
                               " && wc -c < /tmp/p", 1),
    ("python3 2M sum", "python3 -c 'print(sum(range(2000000)))'", 1),
]


def run_case(env, name, cmd, iters):
    times, out, code = [], "", 0
    for _ in range(iters):
        t0 = time.time()
        r = env.execute(cmd)
        times.append(round(time.time() - t0, 3))
        out, code = r["output"], r["exit_code"]
    first = out.strip().splitlines()[-1] if out.strip() else ""
    return {"case": name, "median_s": round(statistics.median(times), 3),
            "runs": times, "exit": code, "last_line": first[:70]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="include cases needing guest network")
    ap.add_argument("--only-net", action="store_true", help="run only the network cases")
    ap.add_argument("--out", default=os.path.join(HERE, "results-plugin.json"))
    args = ap.parse_args()

    results = []
    provider = UnkernelProvider()
    if not args.only_net:
        env = env_for(provider)
        t0 = time.time()
        env.ensure_started()
        boot = round(time.time() - t0, 2)
        print(f"guest resident after {boot}s\n", flush=True)

        for name, cmd, iters in CASES:
            row = run_case(env, name, cmd, iters)
            results.append(row)
            print(f"  {row['median_s']:>8.3f}s  {name:<26} exit={row['exit']}  {row['last_line']}", flush=True)
        env.cleanup()
    else:
        boot = None

    if args.all or args.only_net:
        print("\n  (network on — fresh guest)", flush=True)
        env = env_for(provider, network=True)
        env.ensure_started()
        for name, cmd, iters in NET_CASES:
            row = run_case(env, name, cmd, iters)
            results.append(row)
            print(f"  {row['median_s']:>8.3f}s  {name:<26} exit={row['exit']}  {row['last_line']}", flush=True)
        env.cleanup()

    json.dump({"boot_s": boot, "cases": results}, open(args.out, "w"), indent=1)
    print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
