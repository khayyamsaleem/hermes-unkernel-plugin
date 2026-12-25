#!/usr/bin/env python3
"""Capability probes for what this backend is documented as *bad at*.

Checks the claims the skill and README make, with evidence, on the Debian guest:

  1. systemd: is there a service manager, and can a unit be started?
  2. cgroups: is cgroup v2 writable, which is what a service manager needs?
  3. x86_64: can the guest run an x86_64 binary (qemu-user escape hatch)? Needs --network.
  4. background jobs: does `cmd &` survive the command that started it?

    python tests/bench/capability_probes.py
    python tests/bench/capability_probes.py --network
    python tests/bench/capability_probes.py --network --disk   # root on a 4 GiB data disk, not in RAM
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import _envs  # noqa: E402

FINDINGS: list[dict] = []


def record(probe: str, verdict: str, detail: str) -> None:
    FINDINGS.append({"probe": probe, "verdict": verdict, "detail": detail})
    mark = {"SUPPORTED": "yes ", "NOT-SUPPORTED": "no  ", "PARTIAL": "part", "NOTE": "note"}[verdict]
    print(f"  [{mark}] {probe}: {detail}", flush=True)


def flat(text: str, limit: int = 200) -> str:
    return text.strip().replace("\n", " | ")[:limit]


def probe_identity(env) -> None:
    r = env.execute("head -1 /etc/os-release; echo -n 'root: '; df -h / | awk 'NR==2 {print $1, $2}'; "
                    "echo -n 'init: '; cat /proc/1/comm; echo -n 'user: '; id -un; "
                    "echo -n 'sudo: '; sudo -n true 2>&1 && echo passwordless; "
                    "echo -n 'python3: '; command -v python3 || echo '(none)'", timeout=60)
    record("image identity", "NOTE", flat(r["output"]))


def probe_systemd(env) -> None:
    r = env.execute("echo -n 'pid1: '; cat /proc/1/comm; echo -n 'systemctl: '; command -v systemctl || echo '(none)'; "
                    "echo -n 'units: '; ls /usr/lib/systemd/system 2>/dev/null | wc -l; "
                    "echo -n 'running: '; (systemctl is-system-running 2>&1 | head -1) || true")
    out = r["output"]
    pid1 = out.split("pid1:")[-1].splitlines()[0].strip() if "pid1:" in out else "?"
    if "systemctl: (none)" in out:
        record("systemd as PID 1 manager", "NOT-SUPPORTED", f"no `systemctl` binary; PID 1 is `{pid1}`")
    elif "running: running" in out or "running: degraded" in out:
        record("systemd as PID 1 manager", "SUPPORTED", f"PID 1 is `{pid1}`")
    else:
        record("systemd as PID 1 manager", "NOT-SUPPORTED", f"PID 1 is `{pid1}`: {flat(out, 160)}")


def probe_user_manager(env) -> None:
    r = env.execute("command -v systemd || echo '(none)'", timeout=30)
    if "(none)" in r["output"]:
        record("systemd --user manager", "NOT-SUPPORTED", "no `systemd` binary in the image")
    else:
        record("systemd --user manager", "NOTE", f"a systemd binary exists: {flat(r['output'])}")


def probe_cgroups(env) -> None:
    r = env.execute("echo -n 'mount: '; grep -E ' /sys/fs/cgroup ' /proc/self/mounts | cut -d' ' -f1-3; "
                    "echo -n 'controllers: '; cat /sys/fs/cgroup/cgroup.controllers 2>&1 | head -1; "
                    "echo -n 'writable: '; (sudo -n mkdir /sys/fs/cgroup/probe 2>&1 && echo yes) || echo no")
    out = r["output"]
    record("cgroup v2 writable (what a manager needs)", "SUPPORTED" if "writable: yes" in out else "NOT-SUPPORTED",
           flat(out))


def probe_background_jobs(env) -> None:
    env.execute("nohup sh -c 'sleep 4; echo late > /tmp/bg.txt' >/dev/null 2>&1 &", timeout=30)
    first = env.execute("cat /tmp/bg.txt 2>/dev/null || echo not-yet", timeout=30)
    second = env.execute("sleep 5; cat /tmp/bg.txt 2>/dev/null || echo missing", timeout=30)
    survived = "late" in second["output"]
    record("shell background job outlives its command", "SUPPORTED" if survived else "NOT-SUPPORTED",
           f"immediately: {flat(first['output'], 30)!r}; 5 s later: {flat(second['output'], 30)!r}")


def probe_x86_64(env, network: bool) -> None:
    if not network:
        record("x86_64 via qemu-user", "NOTE", "needs the network to install qemu-user; run with --network")
        return
    r = env.execute("export DEBIAN_FRONTEND=noninteractive; (sudo -n apt-get -qq update && "
                    "sudo -n -E apt-get -qq install -y --no-install-recommends qemu-user curl ca-certificates) "
                    ">/tmp/apt.log 2>&1 && echo installed || { echo failed; tail -3 /tmp/apt.log; }", timeout=900)
    if "installed" not in r["output"]:
        count = env.execute("grep -c 'No space left' /tmp/apt.log || true")["output"].strip()
        full = count not in ("", "0")
        why = ("the guest root is RAM-backed (half of mem_mb) and qemu-user unpacks every architecture's "
               "emulator; run with --disk" if full else flat(r["output"]))
        record("x86_64 via qemu-user", "NOT-SUPPORTED", f"could not install qemu-user: {why}")
        return
    # A static x86_64 payload: busybox-static from Alpine's x86_64 index, so no version is guessed.
    base = "https://dl-cdn.alpinelinux.org/alpine/latest-stable/main/x86_64"
    r = env.execute(f"cd /tmp && curl -fsS -o idx.tgz {base}/APKINDEX.tar.gz && tar -xzf idx.tgz APKINDEX && "
                    "v=$(awk '/^P:busybox-static$/{f=1} f&&/^V:/{print substr($0,3); exit}' APKINDEX) && "
                    f"curl -fsS -o bb.apk {base}/busybox-static-$v.apk && tar -xzf bb.apk bin/busybox.static 2>/dev/null; "
                    "echo -n 'via qemu: '; qemu-x86_64 ./bin/busybox.static uname -m 2>&1 | head -1; "
                    "echo -n 'direct: '; ./bin/busybox.static uname -m 2>&1 | head -1", timeout=300)
    out = r["output"]
    if "via qemu: x86_64" in out:
        record("x86_64 via qemu-user", "SUPPORTED", f"a static x86_64 binary ran in the aarch64 guest: {flat(out)}")
    else:
        record("x86_64 via qemu-user", "NOT-SUPPORTED", flat(out))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", action="store_true", help="needed for the qemu-user probe")
    ap.add_argument("--disk", action="store_true",
                    help="give the guest a data disk, which also moves the root's writable layer off RAM")
    ap.add_argument("--out", default=os.path.join(HERE, "capabilities-debian.json"))
    args = ap.parse_args()

    print(f"capability probes (debian, network={'on' if args.network else 'off'}, "
          f"disk={'on' if args.disk else 'off'})", flush=True)
    disks = tempfile.mkdtemp(prefix="unkernel-caps-") if args.disk else None
    extra = {"persistent_disk": True, "sandbox_dir": disks} if disks else {}
    env = _envs.unkernel(task_id="caps", network=args.network, timeout=900, **extra)
    try:
        probe_identity(env)
        probe_systemd(env)
        probe_user_manager(env)
        probe_cgroups(env)
        probe_background_jobs(env)
        probe_x86_64(env, args.network)
    finally:
        env.cleanup()
        if disks:
            shutil.rmtree(disks, ignore_errors=True)
    with open(args.out, "w") as fh:
        json.dump(FINDINGS, fh, indent=1)
    print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
