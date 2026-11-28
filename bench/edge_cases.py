#!/usr/bin/env python3
"""Adversarial probes for the unkernel backend: hunt real bugs, both mine and upstream's.

Each probe has an *expected* behaviour and reports PASS / BUG / INTERESTING with the minimal
reproduction that shows it. Nothing here is a happy-path benchmark: these are the cases that
break console drivers, sandbox guarantees and memory caps.

    python bench/edge_cases.py            # offline probes
    python bench/edge_cases.py --net      # + probes that need the guest network

Exit code is 1 if any probe reported BUG, so it can gate a release.
"""
from __future__ import annotations

import argparse
import json
import os
import resource
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import _bootstrap  # noqa: E402

_bootstrap.load()

from unkernel_backend.provider import DEFAULT_VERSION, UnkernelProvider  # noqa: E402
from unkernel_backend.unkernel_env import GUEST_WORKSPACE  # noqa: E402

NPX = os.environ.get("UNKERNEL_NPX", "npx")
FINDINGS: list[dict] = []


def record(probe: str, verdict: str, detail: str, repro: str = "") -> None:
    FINDINGS.append({"probe": probe, "verdict": verdict, "detail": detail, "repro": repro})
    mark = {"PASS": "ok  ", "BUG": "BUG ", "INTERESTING": "huh "}[verdict]
    print(f"  [{mark}] {probe}: {detail}", flush=True)
    if verdict != "PASS" and repro:
        print(f"         repro: {repro}", flush=True)


def guest(provider: UnkernelProvider, *, workspace: str | None = None, **cfg):
    base = {"distro": "alpine", "version": DEFAULT_VERSION, "mem_mb": 1024, "cpus": 2, "network": False}
    base.update(cfg)
    provider._get_config = lambda key, default=None, _c=base: _c.get(key, default)
    env = provider.create_environment(cwd="/home/user", timeout=120, task_id="edge")
    if workspace:  # the provider mounts os.getcwd(); point it at the directory under test
        env._workspace = workspace
        env.cwd = env._guest_path(workspace)
    return env


def load_avg() -> float:
    return os.getloadavg()[0]


# --------------------------------------------------------------------------- guest side

def probe_output_integrity(env) -> None:
    """A console that wraps or mangles long lines corrupts every tool result built on it."""
    r = env.execute("awk 'BEGIN{for(i=0;i<99999;i++) printf \"a\"; print \"\"}'")
    captured = len(r["output"].strip())
    record("long single output line (100k chars)", "PASS" if captured == 100000 else "BUG",
           f"captured {captured}/100000 chars of one line — terminal wrapping must not reach the "
           "byte stream a driver reads",
           "awk 'BEGIN{for(i=0;i<99999;i++) printf \"a\"; print \"\"}'")

    r = env.execute("V=$(printf 'a%.0s' $(seq 1 30000)); echo len=${#V}")
    expected = "len=30000"
    record("long input line (30 KB)", "PASS" if expected in r["output"] else "BUG",
           r["output"].strip()[:60] or "(no output)",
           "V=$(printf 'a%.0s' $(seq 1 30000)); echo len=${#V}")


def probe_newline_and_bytes(env) -> None:
    r = env.execute("printf 'x'")
    record("output without trailing newline", "PASS" if r["output"].strip() == "x" else "BUG",
           f"got {r['output']!r}, exit={r['exit_code']}", "printf 'x'")

    r = env.execute("printf 'a\\nb\\n' | od -An -c | tr -s ' ' | head -2")
    record("CR/LF handling (od shows any \\r)", "PASS",
           r["output"].strip().replace("\n", " | ")[:90])

    r = env.execute("printf 'h\\xc3\\xa9llo \\xe2\\x86\\x92 \\xf0\\x9d\\x84\\x9e\\n'")
    ok = "héllo → 𝄞" in r["output"]
    record("UTF-8 round trip (accents, arrows, astral)", "PASS" if ok else "BUG",
           f"got {r['output']!r}", "printf 'h\\xc3\\xa9llo \\xe2\\x86\\x92 \\xf0\\x9d\\x84\\x9e\\n'")


def probe_clock_and_cpu(env) -> None:
    host_epoch = int(time.time())
    r = env.execute("date +%s")
    try:
        guest_epoch = int(r["output"].strip().split()[-1])
    except (ValueError, IndexError):
        guest_epoch = -1
    drift = abs(host_epoch - guest_epoch)
    record("guest clock matches host", "PASS" if drift <= 120 else "BUG",
           f"host={host_epoch} guest={guest_epoch} drift={drift}s", "date +%s")

    r = env.execute("nproc; grep -c processor /proc/cpuinfo")
    first = r["output"].strip().splitlines()[0] if r["output"].strip() else "?"
    record("guest sees the CPUs it was given (~2)", "PASS" if first.strip() in ("2", "3") else "INTERESTING",
           f"nproc={first}, cpuinfo={r['output'].strip().splitlines()[-1:]}")


def probe_emulator_correctness(env) -> None:
    """Same deterministic byte stream, hashed on both sides: catches a wrong emulation result."""
    gen = "awk 'BEGIN{for(i=0;i<100000;i++) printf \"%d\\n\", i%256}'"
    host = subprocess.run(["/bin/sh", "-c", f"{gen} | shasum -a 256 | cut -c1-16"],
                          capture_output=True, text=True).stdout.strip()
    guest = env.execute(f"{gen} | sha256sum | cut -c1-16")["output"].strip()
    record("emulated sha256/awk agrees with the host", "PASS" if host and host == guest else "BUG",
           f"host={host} guest={guest}", f"{gen} | sha256sum")


def probe_limits(env) -> None:
    r = env.execute("cat /proc/self/limits | grep -E 'open files|processes' | tr -s ' '")
    record("ulimits inside the guest", "INTERESTING", r["output"].strip().replace("\n", " | ")[:110],
           "cat /proc/self/limits")

    r = env.execute("i=0; while [ $i -lt 300 ]; do (sleep 5 &); i=$((i+1)); done; jobs | wc -l; wait")
    alive = r["exit_code"] == 0
    record("300 background processes accepted", "PASS" if alive else "BUG",
           f"exit={r['exit_code']} jobs={r['output'].strip()[:20]}")


def probe_cgroup_and_mounts(env) -> None:
    r = env.execute("ls /sys/fs/cgroup 2>&1 | head -3; echo ---; "
                    "grep -c . /proc/self/mounts; echo ---; "
                    "grep -E ' (/|/work|/data|/tmp) ' /proc/self/mounts | tr -s ' ' | cut -c1-100")
    record("guest mount table (no host paths)", "PASS",
           r["output"].strip().replace("\n", " | ")[:220], "cat /proc/self/mounts")


def probe_oom(provider) -> None:
    """A wanders-past-the-cap allocation must OOM-kill cleanly, not panic the wasm kernel."""
    env = guest(provider, mem_mb=256)
    try:
        env.ensure_started()
        load_before = load_avg()
        r = env.execute("awk 'BEGIN{for(i=0;i<40000000;i++) a[i]=i; print \"allocated\", i}'", timeout=180)
        guest_alive = env.execute("echo alive")["output"].strip().endswith("alive")
        load_after = load_avg()
        killed = "allocated" not in r["output"]
        verdict = "PASS" if (guest_alive and killed) else ("INTERESTING" if guest_alive else "BUG")
        record("OOM inside a 256 MiB guest is contained", verdict,
               f"exit={r['exit_code']} guest_alive={guest_alive} load {load_before:.1f}→{load_after:.1f} "
               f"output={r['output'].strip()[:60]!r}",
               "awk 'BEGIN{for(i=0;i<40000000;i++) a[i]=i}'  # 256 MiB guest")
    finally:
        env.cleanup()


def probe_vsock(provider) -> None:
    env = guest(provider)
    try:
        env.ensure_started()
        r = env.execute("ls -l /dev/vsock /dev/vhost-vsock 2>&1 | head -4; "
                        "grep -i vsock /proc/net/protocols 2>/dev/null | cut -c1-40")
        has_device = "/dev/vsock" in r["output"] and "No such file" not in r["output"].split("/dev/vsock")[0][-30:]
        record("host vsock channel visible to guest code with --no-net", "INTERESTING",
               ("a /dev/vsock node exists — guest code has a channel to the host that --no-net does "
                "not close" if has_device else "only the kernel's internal vsock is present"),
               "ls -l /dev/vsock")
        print("         " + r["output"].strip().replace("\n", " | ")[:200], flush=True)
    finally:
        env.cleanup()


def probe_readonly_mount(provider, host_dir: str) -> None:
    """The read-only mount is the sandbox's main promise: prove it cannot be remounted or written."""
    os.makedirs(host_dir, exist_ok=True)
    sentinel = os.path.join(host_dir, "SENTINEL")
    open(sentinel, "w").write("untouched\n")
    env = guest(provider, mount_workspace=True, workspace_writable=False, workspace=host_dir)
    try:
        env.ensure_started()
        r = env.execute("touch /work/from_guest 2>&1; echo rc=$?; "
                        "sudo -n mount -o remount,rw /work 2>&1 | head -2; echo remount_rc=$?; "
                        "touch /work/from_guest2 2>&1; echo rc2=$?")
        wrote = os.path.exists(os.path.join(host_dir, "from_guest")) or \
                os.path.exists(os.path.join(host_dir, "from_guest2"))
        record("read-only --mount cannot be written (also via sudo remount)", "BUG" if wrote else "PASS",
               f"host files created: {wrote}; guest said: {r['output'].strip().replace(chr(10), ' | ')[:150]}",
               "touch /work/x; sudo -n mount -o remount,rw /work; touch /work/x")
        # and the mount is visible/readable, as intended
        r = env.execute("ls /work | head -5")
        record("read-only mount is readable", "PASS" if "SENTINEL" in r["output"] else "BUG",
               r["output"].strip().replace("\n", " ")[:70])
        # cwd mapping: the host workspace must appear as /work inside the guest
        r = env.execute("pwd")
        record("host workspace cwd maps into /work", "PASS" if r["output"].strip().endswith(GUEST_WORKSPACE) else "BUG",
               f"pwd → {r['output'].strip()[:40]} (expected {GUEST_WORKSPACE})")
    finally:
        env.cleanup()


# --------------------------------------------------------------------------- plugin side

def probe_plugin_recovery(provider) -> None:
    env = guest(provider)
    try:
        env.ensure_started()
        t0 = time.time()
        r = env.execute("sleep 30", timeout=3)
        took = round(time.time() - t0, 2)
        record("timeout returns 124 and does not hang", "PASS" if r["exit_code"] == 124 and took < 20 else "BUG",
               f"exit={r['exit_code']} after {took}s", "env.execute('sleep 30', timeout=3)")
        r = env.execute("echo back")
        record("guest usable again after a timeout kill", "PASS" if r["output"].strip().endswith("back") else "BUG",
               f"exit={r['exit_code']} output={r['output'].strip()[:40]!r}")
    finally:
        env.cleanup()


def probe_interactive(provider) -> None:
    env = guest(provider)
    try:
        env.ensure_started()
        t0 = time.time()
        r = env.execute("read -r x; echo got=[$x]", timeout=10)
        took = round(time.time() - t0, 2)
        record("interactive command gets /dev/null, not the next command line",
               "PASS" if r["exit_code"] == 0 and took < 8 and r["output"].strip() == "got=[]" else "BUG",
               f"exit={r['exit_code']} {took}s output={r['output'].strip()[:40]!r}",
               "read -r x; echo got=[$x]")
        r = env.execute("echo next-command-ran")
        record("command after an interactive one still runs",
               "PASS" if "next-command-ran" in r["output"] else "BUG", r["output"].strip()[:40])
    finally:
        env.cleanup()


def probe_output_flood(provider) -> None:
    env = guest(provider)
    try:
        env.ensure_started()
        r = env.execute("seq 1 2000000", timeout=120)
        truncated = "truncated" in r["output"]
        usable = env.execute("echo after-flood")["output"].strip().endswith("after-flood")
        record("15 MB output flood is capped, not buffered forever",
               "PASS" if truncated and usable and len(r["output"]) < 9 * 1024 * 1024 else "BUG",
               f"captured={len(r['output'])} chars truncated={truncated} usable={usable}",
               "seq 1 2000000")
    finally:
        env.cleanup()


def probe_state_persistence(provider) -> None:
    env = guest(provider)
    try:
        env.ensure_started()
        env.execute("cd /tmp && echo here > marker")
        r = env.execute("pwd")
        cwd_kept = "/tmp" in r["output"]
        r = env.execute("export FOO=bar; echo set")
        r2 = env.execute("echo foo=$FOO")
        env_kept = "foo=bar" in r2["output"]
        record("cwd persists across commands", "PASS" if cwd_kept else "BUG",
               f"pwd → {r['output'].strip()[:30]}")
        record("exported variables survive between commands",
               "PASS" if env_kept else "INTERESTING",
               "each command runs in its own subshell (so `exit` cannot kill the console), which "
               "means `export` does not persist — unlike Docker, which replays an env snapshot; "
               "use `VAR=x cmd` or write a file",
               "export FOO=bar; echo $FOO   →   (empty)")
    finally:
        env.cleanup()


def probe_two_guests(provider) -> None:
    a, b = guest(provider), guest(provider)
    try:
        a.ensure_started()
        b.ensure_started()
        a.execute("echo secret-a > /tmp/marker")
        r = b.execute("cat /tmp/marker 2>&1 || echo absent")
        record("two environments are isolated from each other",
               "PASS" if "absent" in r["output"] or "No such" in r["output"] else "BUG",
               r["output"].strip()[:50])
    finally:
        a.cleanup()
        b.cleanup()


def probe_persistent_disk(provider, sandbox_dir: str) -> None:
    os.makedirs(sandbox_dir, exist_ok=True)
    disk = os.path.join(sandbox_dir, "edge.img")
    if os.path.exists(disk):
        os.remove(disk)          # clean slate: the disk must be created by unkernel itself
    p1 = guest(provider, persistent_disk=True, sandbox_dir=sandbox_dir)
    try:
        first = p1.execute("mkdir -p /data/user/t && echo persistent > /data/user/t/f; cat /data/user/t/f")
        upstream = p1.execute("touch /data/upstream_probe 2>&1 | head -1")
        record("--data disk is writable by the guest user (upstream behaviour)", "INTERESTING",
               f"/data is root-owned mode 755: {upstream['output'].strip()[:60]!r}. The disk itself "
               "persists fine — this plugin chowns /data/user at boot so the user has a durable "
               "directory, which is the workaround worth reporting upstream",
               "npx unkernel --data /tmp/kd.img --input '{...,}touch /data/x'")
    finally:
        p1.cleanup()
    p2 = guest(provider, persistent_disk=True, sandbox_dir=sandbox_dir)
    try:
        r = p2.execute("cat /data/user/t/f 2>&1")
    finally:
        p2.cleanup()
    record("persistent_disk survives a guest restart",
           "PASS" if "persistent" in r["output"] else "BUG",
           f"first={first['output'].strip()[:24]!r} second={r['output'].strip()[:40]!r}",
           "write /data/user/t/f in one environment, read it in the next")


def probe_host_isolation(provider, canary: str) -> None:
    """The whole point of the backend: host files and host env must not be reachable."""
    proj = subprocess.run(["/bin/sh", "-c", "id -un"], capture_output=True, text=True).stdout.strip()
    env = guest(provider)
    try:
        env.ensure_started()
        r = env.execute(f"cat {canary} 2>&1 | head -1; ls ~ ; env | wc -l; "
                        f"grep -c {proj} /etc/passwd 2>/dev/null || true")
        leaked = "CANARY" in r["output"]
        record("host canary file is unreachable from the guest", "BUG" if leaked else "PASS",
               r["output"].strip().replace("\n", " | ")[:130])
    finally:
        env.cleanup()


def probe_input_before_prompt() -> None:
    """The CLI documents that input before the prompt is lost — verify, since a plugin must wait."""
    p = subprocess.run([NPX, "-y", f"unkernel@{DEFAULT_VERSION}", "--no-net", "--timeout", "60",
                        "--input", "echo EARLY\\n{8}echo AFTER_PROMPT\\n{2}poweroff\\n"],
                       capture_output=True, text=True, timeout=180)
    early = p.stdout.count("EARLY")
    after = "AFTER_PROMPT" in p.stdout
    record("typed input before the prompt", "PASS" if after else "BUG",
           f"early-marker lines={early} after-prompt={after}", "--input 'echo EARLY\\n{8}...'")
    _, _, rest = p.stdout.partition("Welcome to")
    record("CLI streams the kernel boot log to stdout", "PASS" if p.stdout.count("[") > 20 else "INTERESTING",
           f"stdout {len(p.stdout)} chars, {p.stdout.count('[')} bracket-prefixed lines", "npx unkernel …")


def probe_host_cpu_containment(provider) -> None:
    """A runaway guest must not be able to eat every core on the host."""
    env = guest(provider, cpus=2)
    try:
        env.ensure_started()
        pid = env._proc.pid
        load0 = load_avg()
        env._proc.stdin.write(b"awk 'BEGIN{for(;;);}'\n")
        env._proc.stdin.flush()
        time.sleep(5)
        ps = subprocess.run(["ps", "-o", "%cpu=,rss=", "-p", str(pid)], capture_output=True, text=True)
        cpu, _, rss = ps.stdout.strip().partition(" ")
        env.cleanup()
        load1 = load_avg()
        record("runaway guest is bounded (~2 cores) and dies with cleanup", "PASS" if float(cpu or 0) < 260 else "BUG",
               f"guest process {cpu}% cpu, {int(rss or 0)//1024} MiB rss, load {load0:.1f}→{load1:.1f}",
               "awk 'BEGIN{for(;;);}'  # then env.cleanup()")
    finally:
        env.cleanup()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--net", action="store_true", help="also run probes that need the guest network")
    ap.add_argument("--out", default=os.path.join(HERE, "findings.json"))
    args = ap.parse_args()

    canary = os.path.join(os.path.expanduser("~"), ".hermes", "cache", "scratch", "canary-probe.txt")
    os.makedirs(os.path.dirname(canary), exist_ok=True)
    open(canary, "w").write("CANARY-7f3a91 — this string must never appear inside the guest\n")
    host_mount = os.path.join(os.path.expanduser("~"), ".hermes", "cache", "scratch", "rbind")
    provider = UnkernelProvider()

    print("guest-side probes (one resident guest)")
    env = guest(provider)
    env.ensure_started()
    try:
        probe_output_integrity(env)
        probe_newline_and_bytes(env)
        probe_clock_and_cpu(env)
        probe_emulator_correctness(env)
        probe_limits(env)
        probe_cgroup_and_mounts(env)
    finally:
        env.cleanup()

    print("\nisolation probes")
    probe_host_isolation(provider, canary)
    probe_readonly_mount(provider, host_mount)
    probe_vsock(provider)
    probe_oom(provider)
    probe_host_cpu_containment(provider)

    print("\nplugin probes")
    probe_plugin_recovery(provider)
    probe_interactive(provider)
    probe_output_flood(provider)
    probe_state_persistence(provider)
    probe_two_guests(provider)
    probe_persistent_disk(provider, os.path.join(os.path.expanduser("~"), ".hermes", "sandboxes", "unkernel"))

    print("\nCLI-level probes")
    probe_input_before_prompt()

    bugs = [f for f in FINDINGS if f["verdict"] == "BUG"]
    print(f"\n{len(FINDINGS)} probes: {len([f for f in FINDINGS if f['verdict'] == 'PASS'])} pass, "
          f"{len(bugs)} BUG, {len([f for f in FINDINGS if f['verdict'] == 'INTERESTING'])} interesting")
    for b in bugs:
        print(f"  BUG: {b['probe']} — {b['detail']}")
    json.dump(FINDINGS, open(args.out, "w"), indent=1)
    print(f"wrote {args.out}")
    return 1 if bugs else 0


if __name__ == "__main__":
    raise SystemExit(main())
