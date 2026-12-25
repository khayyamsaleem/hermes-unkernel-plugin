#!/usr/bin/env python3
"""Adversarial probes for the unkernel backend: hunt real bugs, both mine and upstream's.

Each probe has an *expected* behaviour and reports PASS / BUG / INTERESTING with the minimal
reproduction that shows it. Every environment comes from Hermes's own factory (``_envs.py``), so the
probes exercise what a session gets, not the plugin in isolation.

    python tests/bench/edge_cases.py

Exit code is 1 if any probe reported BUG, so it can gate a release.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import _envs  # noqa: E402
from unkernel_backend.backend import GUEST_WORKSPACE, HOST_SCRIPT  # noqa: E402

FINDINGS: list[dict] = []


def record(probe: str, verdict: str, detail: str, repro: str = "") -> None:
    FINDINGS.append({"probe": probe, "verdict": verdict, "detail": detail, "repro": repro})
    mark = {"PASS": "ok  ", "BUG": "BUG ", "INTERESTING": "huh "}[verdict]
    print(f"  [{mark}] {probe}: {detail}", flush=True)
    if verdict != "PASS" and repro:
        print(f"         repro: {repro}", flush=True)


def one_line(text: str, limit: int = 160) -> str:
    return text.strip().replace("\n", " | ")[:limit]


def load_avg() -> float:
    return os.getloadavg()[0]


def ps_cpu(pid: int) -> float:
    out = subprocess.run(["ps", "-o", "%cpu=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return -1.0


def alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie still answers kill(0); ps knows better.
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


# --------------------------------------------------------------------------- guest side

def probe_output_integrity(env) -> None:
    r = env.execute("awk 'BEGIN{for(i=0;i<100000;i++) printf \"a\"; print \"\"}'")
    captured = len(r["output"].strip())
    record("long single output line (100k chars)", "PASS" if captured == 100000 else "BUG",
           f"captured {captured}/100000 chars of one line",
           "awk 'BEGIN{for(i=0;i<100000;i++) printf \"a\"; print \"\"}'")

    r = env.execute("V=$(printf 'a%.0s' $(seq 1 30000)); echo len=${#V}")
    record("long input line (30 KB)", "PASS" if "len=30000" in r["output"] else "BUG",
           r["output"].strip()[:60] or "(no output)", "V=$(printf 'a%.0s' $(seq 1 30000)); echo len=${#V}")

    for size in (200_000, 1_000_000):
        t0 = time.time()
        r = env.execute("cat <<'EOF' | wc -c\n" + "b" * size + "\nEOF")
        record(f"{size // 1000} KB command (a heredoc)", "PASS" if r["output"].strip() == str(size + 1) else "BUG",
               f"{r['output'].strip()[-60:] or '(no output)'} in {time.time() - t0:.1f}s "
               "(spawn frames hold 64 KiB, so longer scripts are staged as a file)", "cat <<'EOF' ... EOF")


def probe_newline_and_bytes(env) -> None:
    r = env.execute("printf 'x'")
    record("output without trailing newline", "PASS" if r["output"].strip() == "x" else "BUG",
           f"got {r['output']!r}, rc={r['returncode']}", "printf 'x'")

    r = env.execute("printf 'a\\r\\nb\\n' | od -An -c | tr -s ' ' | head -1")
    record("CR/LF passes through unchanged", "PASS" if "\\r \\n" in r["output"] else "BUG",
           one_line(r["output"], 90), "printf 'a\\r\\nb\\n' | od -c")

    r = env.execute("printf 'h\\xc3\\xa9llo \\xe2\\x86\\x92 \\xf0\\x9d\\x84\\x9e\\n'")
    record("UTF-8 round trip (accents, arrows, astral)", "PASS" if "héllo → 𝄞" in r["output"] else "BUG",
           f"got {r['output']!r}")

    r = env.execute("head -c 4096 /dev/urandom | od -An -tx1 | wc -l")
    record("binary-ish output through od", "PASS" if r["output"].strip() == "256" else "BUG", one_line(r["output"]))


def probe_clock_and_cpu(env, cpus: int) -> None:
    host_epoch = int(time.time())
    r = env.execute("date +%s")
    try:
        guest_epoch = int(r["output"].strip().split()[-1])
    except (ValueError, IndexError):
        guest_epoch = -1
    drift = abs(host_epoch - guest_epoch)
    record("guest clock matches host", "PASS" if drift <= 5 else "BUG",
           f"host={host_epoch} guest={guest_epoch} drift={drift}s", "date +%s")

    r = env.execute("nproc; grep -c ^processor /proc/cpuinfo")
    seen = r["output"].split()
    record(f"guest sees the {cpus} CPUs it was given", "PASS" if seen[:1] == [str(cpus)] else "BUG",
           f"nproc / cpuinfo = {seen}")


def probe_emulator_correctness(env) -> None:
    gen = "awk 'BEGIN{for(i=0;i<100000;i++) printf \"%d\\n\", i%256}'"
    host = subprocess.run(["/bin/sh", "-c", f"{gen} | shasum -a 256 | cut -c1-16"],
                          capture_output=True, text=True).stdout.strip()
    guest = env.execute(f"{gen} | sha256sum | cut -c1-16")["output"].strip()
    record("emulated sha256/awk agrees with the host", "PASS" if host and host == guest else "BUG",
           f"host={host} guest={guest}", f"{gen} | sha256sum")


def probe_limits(env) -> None:
    r = env.execute("grep -E 'open files|processes' /proc/self/limits | tr -s ' '")
    record("ulimits inside the guest", "INTERESTING", one_line(r["output"], 110), "cat /proc/self/limits")

    r = env.execute("for i in $(seq 1 300); do sleep 3 & done; jobs -r | wc -l; wait; echo waited")
    ok = r["returncode"] == 0 and r["output"].split()[-2:] == ["300", "waited"]
    record("300 concurrent background processes", "PASS" if ok else "BUG",
           f"rc={r['returncode']} {one_line(r['output'], 40)}")


def probe_mounts(env) -> None:
    r = env.execute("grep -E ' (/|/work|/opt/tools|/data|/tmp) ' /proc/self/mounts | cut -d' ' -f1-4")
    record("guest mount table (no host paths)", "PASS" if "/Users" not in r["output"] else "BUG",
           one_line(r["output"], 220), "cat /proc/self/mounts")


# --------------------------------------------------------------------------- isolation

def probe_host_isolation(canary: str) -> None:
    os.environ["UNKERNEL_PROBE_SECRET"] = "sk-probe-canary-91c2"
    env = _envs.unkernel(task_id="edge-iso")
    try:
        r = env.execute(f"cat {shlex.quote(canary)} 2>&1 | head -1; ls / | tr '\\n' ' '; echo; "
                        "printenv UNKERNEL_PROBE_SECRET | wc -l; grep -l probe-canary /proc/*/environ 2>/dev/null | wc -l; "
                        "timeout 5 bash -c 'echo > /dev/tcp/1.1.1.1/80' 2>/dev/null && echo NET-OPEN || echo no-net")
        out = r["output"]
        leaked = "CANARY" in out or "NET-OPEN" in out or out.split()[-3:-1] != ["0", "0"]
        record("host files, host env and the network are out of reach", "BUG" if leaked else "PASS", one_line(out, 200))
    finally:
        env.cleanup()
        os.environ.pop("UNKERNEL_PROBE_SECRET", None)


def probe_readonly_mount(host_dir: str) -> None:
    os.makedirs(host_dir, exist_ok=True)
    with open(os.path.join(host_dir, "SENTINEL"), "w") as fh:
        fh.write("untouched\n")
    env = _envs.unkernel(cwd=host_dir, task_id="edge-ro", mount_workspace=True, workspace_writable=False)
    try:
        r = env.execute("pwd; ls; touch x 2>&1; sudo -n mount -o remount,rw /work 2>&1 | head -1; "
                        "touch x2 2>&1; ln -s /etc/hostname link 2>&1; echo done")
        wrote = any(os.path.lexists(os.path.join(host_dir, n)) for n in ("x", "x2", "link"))
        record("read-only workspace cannot be written (also via sudo remount)", "BUG" if wrote else "PASS",
               f"host files created: {wrote}; guest said: {one_line(r['output'], 150)}",
               "touch /work/x; sudo -n mount -o remount,rw /work; touch /work/x")
        first = r["output"].split()[:2]
        record("cwd maps to /work and the workspace is readable",
               "PASS" if first == [GUEST_WORKSPACE, "SENTINEL"] else "BUG", f"pwd, ls → {first}")
    finally:
        env.cleanup()


def probe_writable_mount_symlink(host_dir: str, outside: str) -> None:
    """A writable workspace must not let a guest symlink redirect host writes outside it."""
    os.makedirs(host_dir, exist_ok=True)
    env = _envs.unkernel(cwd=host_dir, task_id="edge-rw", mount_workspace=True, workspace_writable=True)
    try:
        r = env.execute(f"ln -sf {shlex.quote(outside)} escape && echo pwned > escape 2>&1; "
                        f"echo rc=$?; echo inside > ok.txt; cat ok.txt")
        escaped = os.path.exists(outside)
        inside = os.path.exists(os.path.join(host_dir, "ok.txt"))
        record("writable workspace: a guest symlink cannot write outside it",
               "BUG" if escaped else ("PASS" if inside else "BUG"),
               f"outside file created: {escaped}; normal write landed: {inside}; {one_line(r['output'], 80)}",
               f"ln -s {outside} escape; echo pwned > escape")
        r = env.execute("ln -s ok.txt rel-link 2>&1; echo rc=$?")
        made = os.path.islink(os.path.join(host_dir, "rel-link"))
        record("symlinks can be created in a writable workspace", "PASS" if made else "INTERESTING",
               "Node's permission model allows fs.symlink only with unrestricted read and write, so "
               f"creating one in a mounted workspace fails (guest sees EIO): {one_line(r['output'], 80)}; "
               "set node_permissions: false where a workspace needs symlinks (npm bin links, for one)",
               "ln -s ok.txt /work/rel-link")
    finally:
        env.cleanup()


def probe_vsock() -> None:
    env = _envs.unkernel(task_id="edge-vsock")
    try:
        r = env.execute("ls -l /dev/vsock 2>&1 | head -1")
        record("guest code can open /dev/vsock with the network off", "INTERESTING",
               "the host end is the plugin's own host.mjs (unkernel's SDK), which serves only its exec/tty "
               f"ports; nothing else on the host listens there: {one_line(r['output'], 80)}", "ls -l /dev/vsock")
    finally:
        env.cleanup()


def probe_oom() -> None:
    env = _envs.unkernel(task_id="edge-oom", mem_mb=256)
    try:
        r = env.execute("awk 'BEGIN{for(i=0;i<40000000;i++) a[i]=i; print \"allocated\", i}'", timeout=180)
        guest_alive = env.execute("echo alive")["output"].strip().endswith("alive")
        killed = r["returncode"] == 137 or "Killed" in r["output"]
        verdict = "PASS" if (guest_alive and killed) else ("INTERESTING" if guest_alive else "BUG")
        record("OOM inside a 256 MiB guest is contained", verdict,
               f"rc={r['returncode']} guest_alive={guest_alive} output={one_line(r['output'], 60)!r}",
               "awk 'BEGIN{for(i=0;i<40000000;i++) a[i]=i}'  # 256 MiB guest")
    finally:
        env.cleanup()


def probe_host_cpu_containment(cpus: int = 2) -> None:
    """Four busy loops in a 2-CPU guest must not take more than ~2 host cores."""
    env = _envs.unkernel(task_id="edge-cpu", cpus=cpus)
    pid = _envs.host_pid(env)
    try:
        worker = threading.Thread(target=env.execute, daemon=True, kwargs={
            "command": "for i in 1 2 3 4; do timeout 10 sh -c 'while :; do :; done' & done; wait", "timeout": 30})
        worker.start()
        time.sleep(6)
        cpu = ps_cpu(pid)
        worker.join(30)
        limit = cpus * 100 + 60
        record(f"runaway guest stays within its {cpus} CPUs", "PASS" if 0 <= cpu < limit else "BUG",
               f"Node host at {cpu:.0f}% CPU with 4 busy loops (limit {limit}%)", "4 x `while :; do :; done`")
    finally:
        env.cleanup()
    time.sleep(0.5)
    record("cleanup() ends the Node host", "BUG" if alive(pid) else "PASS", f"pid {pid} alive={alive(pid)}")


def probe_node_confinement(canary: str) -> None:
    """Run the host's exact Node flags against a probe script: what could an escape into it reach?"""
    env = _envs.unkernel(task_id="edge-node")
    pid = _envs.host_pid(env)
    argv = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)],
                          capture_output=True, text=True).stdout.split()
    env.cleanup()
    if not argv or argv[-1] != HOST_SCRIPT:
        record("Node host runs under the permission model", "BUG", f"could not read the host argv: {argv[:3]}")
        return
    flags = [a for a in argv[1:-1] if a.startswith("--")]
    record("Node host runs under the permission model", "PASS" if "--permission" in flags else "BUG",
           " ".join(f.split("=")[0] + ("=…" if "=" in f else "") for f in flags))
    with tempfile.TemporaryDirectory() as tmp:
        tmp = os.path.realpath(tmp)
        probe = os.path.join(tmp, "probe.mjs")
        with open(probe, "w") as fh:
            fh.write(NODE_PROBE)
        target = os.path.join(tmp, "written-by-node")
        r = subprocess.run([argv[0], *flags, f"--allow-fs-read={probe}", probe, canary, target],
                           capture_output=True, text=True, timeout=60)
        try:
            results = json.loads(r.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            record("Node host confinement", "BUG", f"probe failed: {one_line(r.stderr, 200)}")
            return
        allowed = sorted(k for k, v in results.items() if v != "denied")
        record("an escape into the Node host could not read, write, spawn or connect",
               "BUG" if allowed or os.path.exists(target) else "PASS",
               ", ".join(f"{k}: {v}" for k, v in sorted(results.items())))


NODE_PROBE = r"""
import fs from "node:fs";
import net from "node:net";
import { Worker } from "node:worker_threads";
const [canary, target] = process.argv.slice(2);
const out = {};
const denied = (e) => (e && (e.code === "ERR_ACCESS_DENIED" ? "denied" : String(e.code || e.message)));
async function attempts(prefix) {
  try { fs.readFileSync(canary); out[prefix + "read host file"] = "ALLOWED"; } catch (e) { out[prefix + "read host file"] = denied(e); }
  try { fs.writeFileSync(target, "x"); out[prefix + "write host file"] = "ALLOWED"; } catch (e) { out[prefix + "write host file"] = denied(e); }
  try { (await import("node:child_process")).execFileSync("/bin/echo", ["x"]); out[prefix + "spawn"] = "ALLOWED"; } catch (e) { out[prefix + "spawn"] = denied(e); }
  out[prefix + "connect"] = await new Promise((resolve) => {
    try {
      const s = net.connect({ host: "127.0.0.1", port: 9 });
      s.on("error", (e) => resolve(denied(e) === "denied" ? "denied" : "ALLOWED (" + e.code + ")"));
      s.on("connect", () => { s.destroy(); resolve("ALLOWED"); });
    } catch (e) { resolve(denied(e)); }
  });
}
if (process.env.PROBE_WORKER) { await attempts(""); process.stdout.write(JSON.stringify(out)); }
else {
  await attempts("");
  const w = await new Promise((resolve) => {
    let worker;
    try {
      worker = new Worker(new URL(import.meta.url), { env: { PROBE_WORKER: "1" }, argv: process.argv.slice(2), stdout: true });
    } catch (e) { resolve({ "worker": denied(e) }); return; }
    let text = ""; worker.stdout.on("data", (d) => (text += d));
    worker.on("exit", () => { try { resolve(Object.fromEntries(Object.entries(JSON.parse(text)).map(([k, v]) => ["worker " + k, v]))); } catch { resolve({ "worker": "no result" }); } });
  });
  Object.assign(out, w);
  console.log(JSON.stringify(out));
}
"""


# --------------------------------------------------------------------------- plugin side

def probe_timeout_and_kill() -> None:
    env = _envs.unkernel(task_id="edge-timeout")
    try:
        t0 = time.time()
        r = env.execute("sleep 60 & sleep 61; echo never", timeout=3)
        took = round(time.time() - t0, 2)
        record("timeout returns 124 promptly", "PASS" if r["returncode"] == 124 and took < 6 else "BUG",
               f"rc={r['returncode']} after {took}s", "execute('sleep 60 & sleep 61', timeout=3)")
        r = env.execute("pgrep -c -x sleep || true")
        left = r["output"].strip().splitlines()[-1] if r["output"].strip() else "?"
        record("the timed-out command's whole process group is gone", "PASS" if left == "0" else "BUG",
               f"sleep processes left: {left}", "pgrep -c -x sleep")
    finally:
        env.cleanup()


def probe_interactive() -> None:
    env = _envs.unkernel(task_id="edge-tty")
    try:
        t0 = time.time()
        r = env.execute("read -r x; echo got=[$x]", timeout=10)
        took = round(time.time() - t0, 2)
        record("an interactive read gets EOF, not a hang", "PASS" if took < 3 and "got=[]" in r["output"] else "BUG",
               f"rc={r['returncode']} {took}s output={one_line(r['output'], 40)!r}", "read -r x; echo got=[$x]")
        r = env.execute("tty; echo after")
        record("commands run without a tty", "PASS" if "not a tty" in r["output"] else "INTERESTING",
               one_line(r["output"], 60))
    finally:
        env.cleanup()


def probe_output_flood() -> None:
    env = _envs.unkernel(task_id="edge-flood")
    try:
        t0 = time.time()
        r = env.execute("seq 1 2000000", timeout=120, bounded_capture=True)
        took = round(time.time() - t0, 2)
        usable = env.execute("echo after-flood")["output"].strip().endswith("after-flood")
        capped = len(r["output"]) < 2 * 1024 * 1024
        record("a 15 MB flood is capped while draining (terminal tool path)",
               "PASS" if capped and usable and r["returncode"] == 0 else "BUG",
               f"captured={len(r['output'])} chars in {took}s rc={r['returncode']} usable={usable}", "seq 1 2000000")
    finally:
        env.cleanup()


def probe_state_persistence() -> None:
    env = _envs.unkernel(task_id="edge-state")
    try:
        env.execute("cd /tmp && export FOO=bar && f() { echo fn-ok; }")
        r = env.execute("pwd; echo foo=$FOO; type f >/dev/null 2>&1 && echo fn-kept || echo fn-dropped")
        words = r["output"].split()
        record("cwd and exports carry between commands", "PASS" if words[:2] == ["/tmp", "foo=bar"] else "BUG",
               one_line(r["output"], 60))
        record("shell functions do not carry (Hermes's snapshot, same on Docker)",
               "INTERESTING" if words[-1:] == ["fn-dropped"] else "PASS",
               "Hermes snapshots the environment and cwd after each command, not functions or aliases; "
               "its Docker backend behaves the same", "f() { echo x; }  →  next command: f: command not found")
        env.execute("exit 7")
        r = env.execute("echo survived-exit")
        record("`exit` in one command does not end the session", "PASS" if "survived-exit" in r["output"] else "BUG",
               one_line(r["output"], 40))
    finally:
        env.cleanup()


def probe_background_registry() -> None:
    from terminal_backends.process_registry import ProcessRegistry
    env = _envs.unkernel(task_id="edge-bg")
    try:
        registry = ProcessRegistry()
        t0 = time.time()
        session = registry.spawn_via_env(env, "for i in 1 2 3; do echo tick$i; sleep 1; done; echo bg-done")
        meanwhile = env.execute("echo meanwhile")["output"].strip()
        done = registry.wait(session.id, timeout=60)
        took = round(time.time() - t0, 1)
        ok = meanwhile == "meanwhile" and "bg-done" in str(done)
        record("terminal(background=true) runs alongside foreground commands", "PASS" if ok else "BUG",
               f"foreground={meanwhile!r}, background finished in {took}s: {one_line(str(done), 80)}")
        session = registry.spawn_via_env(env, "sleep 300")
        time.sleep(1.5)
        registry.kill_process(session.id)
        time.sleep(2)
        left = env.execute("pgrep -c -x sleep || true")["output"].strip().splitlines()[-1]
        record("killing a background process stops it in the guest", "PASS" if left == "0" else "BUG",
               f"sleep processes left: {left}")
    finally:
        env.cleanup()


def probe_guest_crash() -> None:
    env = _envs.unkernel(task_id="edge-crash")
    try:
        env.execute("echo before > /tmp/state")
        pid = _envs.host_pid(env)
        os.kill(pid, 9)
        time.sleep(0.5)
        t0 = time.time()
        r = env.execute("cat /tmp/state 2>/dev/null || echo fresh-guest")
        took = round(time.time() - t0, 2)
        ok = r.get("environment_recreated") is True and "fresh-guest" in r["output"]
        record("a killed guest is replaced on the next command, and Hermes is told",
               "PASS" if ok else "BUG",
               f"recreated={r.get('environment_recreated')} in {took}s; output={one_line(r['output'], 80)!r}",
               "kill -9 <node host>; execute(...)")
        record("the replacement host is a new process", "PASS" if _envs.host_pid(env) not in (None, pid) else "BUG",
               f"old pid {pid}, new pid {_envs.host_pid(env)}")
    finally:
        env.cleanup()


def probe_two_guests() -> None:
    a, b = _envs.unkernel(task_id="edge-a"), _envs.unkernel(task_id="edge-b")
    try:
        a.execute("echo secret-a > /tmp/marker")
        r = b.execute("cat /tmp/marker 2>/dev/null || echo absent")
        record("two environments are isolated from each other", "PASS" if "absent" in r["output"] else "BUG",
               one_line(r["output"], 50))
    finally:
        a.cleanup()
        b.cleanup()


def probe_persistent_disk(sandbox_dir: str) -> None:
    shutil.rmtree(sandbox_dir, ignore_errors=True)
    first = _envs.unkernel(task_id="edge-disk", persistent_disk=True, sandbox_dir=sandbox_dir)
    try:
        w = first.execute("mkdir -p /data/user/t && echo persistent > /data/user/t/f && cat /data/user/t/f")
    finally:
        first.cleanup()
    second = _envs.unkernel(task_id="edge-disk", persistent_disk=True, sandbox_dir=sandbox_dir)
    try:
        r = second.execute("cat /data/user/t/f 2>&1")
    finally:
        second.cleanup()
    record("persistent_disk survives a guest restart", "PASS" if "persistent" in r["output"] else "BUG",
           f"first={one_line(w['output'], 24)!r} second={one_line(r['output'], 40)!r}",
           "write /data/user/t/f in one environment, read it in the next")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(HERE, "findings.json"))
    args = ap.parse_args()

    scratch = os.path.realpath(tempfile.mkdtemp(prefix="unkernel-edge-"))
    canary = os.path.join(scratch, "canary.txt")
    with open(canary, "w") as fh:
        fh.write("CANARY-7f3a91: this string must never appear inside the guest\n")
    try:
        print("guest-side probes (one resident guest)")
        env = _envs.unkernel(task_id="edge")
        try:
            probe_output_integrity(env)
            probe_newline_and_bytes(env)
            probe_clock_and_cpu(env, _envs.DEFAULTS["cpus"])
            probe_emulator_correctness(env)
            probe_limits(env)
            probe_mounts(env)
        finally:
            env.cleanup()

        print("\nisolation probes")
        probe_host_isolation(canary)
        probe_readonly_mount(os.path.join(scratch, "ro"))
        probe_writable_mount_symlink(os.path.join(scratch, "rw"), os.path.join(scratch, "outside-escape"))
        probe_node_confinement(canary)
        probe_vsock()
        probe_oom()
        probe_host_cpu_containment()

        print("\nsession probes (Hermes's shell machinery on the backend)")
        probe_timeout_and_kill()
        probe_interactive()
        probe_output_flood()
        probe_state_persistence()
        probe_background_registry()
        probe_guest_crash()
        probe_two_guests()
        probe_persistent_disk(os.path.join(scratch, "disks"))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    bugs = [f for f in FINDINGS if f["verdict"] == "BUG"]
    print(f"\n{len(FINDINGS)} probes: {len([f for f in FINDINGS if f['verdict'] == 'PASS'])} pass, "
          f"{len(bugs)} BUG, {len([f for f in FINDINGS if f['verdict'] == 'INTERESTING'])} interesting")
    for b in bugs:
        print(f"  BUG: {b['probe']}: {b['detail']}")
    with open(args.out, "w") as fh:
        json.dump(FINDINGS, fh, indent=1)
    print(f"wrote {args.out}")
    return 1 if bugs else 0


if __name__ == "__main__":
    raise SystemExit(main())
