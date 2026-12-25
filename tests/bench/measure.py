#!/usr/bin/env python3
"""Use-case matrix: the unkernel backend against Hermes's built-in Docker backend.

Both environments come from Hermes's own factory (see ``_envs.py``), so each command goes through the
same shell machinery a session uses; the only difference is the sandbox underneath. Same distro
(Debian 13) and limits (2 CPUs, 1 GiB) on both sides. Wall-clock seconds, median of the repeats.

    python tests/bench/measure.py                 # unkernel + docker
    python tests/bench/measure.py --only unkernel
    python tests/bench/measure.py --net           # + cases that need the network (apt, https)
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import _envs  # noqa: E402
from unkernel_backend.provider import DEFAULT_VERSION  # noqa: E402

PAYLOAD = "x" * 299_999 + "\n"

# name, command, repeats, execute() keyword arguments
CASES = [
    ("`true` (latency floor)", "true", 10, {}),
    ("`echo hello`", "echo hello", 5, {}),
    ("`exit 42`", "exit 42", 3, {}),
    ("exported var + cwd from the previous command", "echo $BENCH_VAR:$PWD", 3, {}),
    ("300 KB on stdin", "wc -c", 3, {"stdin_data": PAYLOAD}),
    ("write then read 1 MiB", "dd if=/dev/zero of=/tmp/f bs=1024 count=1024 2>/dev/null; wc -c < /tmp/f; rm -f /tmp/f", 3, {}),
    ("`grep -rl` over 200 files", "mkdir -p /tmp/d; for i in $(seq 1 200); do echo needle$i > /tmp/d/f$i; done; "
                                   "grep -rl needle /tmp/d | wc -l; rm -rf /tmp/d", 3, {}),
    ("spawn 200 processes", "for i in $(seq 1 200); do (true) & done; wait; echo done", 3, {}),
    ("`seq 1 200000 \\| wc -l`", "seq 1 200000 | wc -l", 3, {}),
    ("print 100k lines (590 KB captured)", "seq 1 100000", 3, {}),
    ("`seq 1 1000000 \\| sort -n \\| tail -1`", "seq 1 1000000 | sort -n | tail -1", 2, {}),
    ("sha256 of 64 MiB", "dd if=/dev/zero bs=1M count=64 2>/dev/null | sha256sum | cut -c1-16", 2, {}),
    ("`gzip -9` of 8 MiB", "dd if=/dev/zero bs=1M count=8 2>/dev/null | gzip -9 | wc -c", 2, {}),
    ("2M-iteration `awk` sum", "awk 'BEGIN{for(i=0;i<2000000;i++)s+=i; print s}'", 2, {}),
    ("200k-iteration bash loop", "i=0; s=0; while [ $i -lt 200000 ]; do s=$((s+i)); i=$((i+1)); done; echo $s", 1, {}),
    ("timeout: `sleep 30` at timeout=2", "sleep 30", 1, {"timeout": 2}),
    ("first command after the timeout", "echo still-here", 1, {}),
]

NET_CASES = [
    ("`apt-get update` + install jq, then use it",
     "S=$(command -v sudo >/dev/null && echo 'sudo -n'); $S apt-get -qq update >/dev/null 2>&1 && "
     "$S env DEBIAN_FRONTEND=noninteractive apt-get -qq install -y jq >/dev/null 2>&1; echo '{\"a\":42}' | jq .a", 1, {"timeout": 600}),
    ("fetch a page over https (`jq` host, apt's https)",
     "S=$(command -v sudo >/dev/null && echo 'sudo -n'); command -v curl >/dev/null || "
     "$S env DEBIAN_FRONTEND=noninteractive apt-get -qq install -y curl >/dev/null 2>&1; "
     "curl -sS -o /dev/null -w '%{http_code} %{size_download}\\n' https://deb.debian.org/debian/", 1, {"timeout": 300}),
]


def last_line(output: str) -> str:
    lines = output.strip().splitlines()
    return lines[-1][:70] if lines else ""


def run_case(env, name, cmd, repeats, kwargs):
    times, result = [], {}
    for _ in range(repeats):
        t0 = time.perf_counter()
        result = env.execute(cmd, **kwargs)
        times.append(round(time.perf_counter() - t0, 3))
    return {"case": name, "median_s": round(statistics.median(times), 3), "runs": times,
            "returncode": result.get("returncode"), "last_line": last_line(result.get("output", ""))}


def run_backend(label, make, cases) -> dict:
    print(f"\n== {label}", flush=True)
    t0 = time.perf_counter()
    env = make()
    created = time.perf_counter() - t0
    first = env.execute("echo ready")
    cold = time.perf_counter() - t0
    print(f"  {created:8.3f}s  create the environment", flush=True)
    print(f"  {cold:8.3f}s  create + first command ({last_line(first['output'])})", flush=True)
    rows = []
    try:
        env.execute("cd /tmp && export BENCH_VAR=kept")
        for name, cmd, repeats, kwargs in cases:
            row = run_case(env, name, cmd, repeats, kwargs)
            rows.append(row)
            print(f"  {row['median_s']:8.3f}s  {name:<46} rc={row['returncode']}  {row['last_line']}", flush=True)
    finally:
        t1 = time.perf_counter()
        env.cleanup()
        cleanup = time.perf_counter() - t1
    print(f"  {cleanup:8.3f}s  cleanup", flush=True)
    return {"create_s": round(created, 3), "cold_first_command_s": round(cold, 3),
            "cleanup_s": round(cleanup, 3), "cases": rows}


def describe_host() -> dict:
    info = {"machine": platform.machine(), "os": f"{platform.system()} {platform.release()}",
            "unkernel": DEFAULT_VERSION, "docker_image": _envs.DOCKER_IMAGE}
    node = shutil.which("node")
    if node:
        info["node"] = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip()
    try:
        info["docker"] = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"],
                                        capture_output=True, text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    if sys.platform == "darwin":
        info["cpu"] = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True).stdout.strip()
    return info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["unkernel", "docker"])
    ap.add_argument("--net", action="store_true", help="also run cases that need the network")
    ap.add_argument("--out", default=os.path.join(HERE, "results-plugin.json"))
    args = ap.parse_args()

    results = {"host": describe_host(), "backends": {}}
    print(json.dumps(results["host"]), flush=True)
    backends = {
        "unkernel": (lambda net=False: _envs.unkernel(network=net)),
        "docker": (lambda net=False: _envs.docker()),
    }
    for name, make in backends.items():
        if args.only and name != args.only:
            continue
        results["backends"][name] = run_backend(f"{name} (offline matrix)", make, CASES)
        if args.net:
            results["backends"][f"{name}-net"] = run_backend(f"{name} (network on)", lambda m=make: m(net=True), NET_CASES)

    with open(args.out, "w") as fh:
        json.dump(results, fh, indent=1)
    print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
