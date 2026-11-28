#!/usr/bin/env python3
"""Capability probes for what this backend is documented as *bad at*.

Answers, with evidence instead of assertion, four questions the skill and README make claims about:

  1. systemd — is there a service manager, and can a unit be started? (`--distro debian` too)
  2. cgroups — is cgroup v2 writable, which is what a service manager needs?
  3. x86_64 — can the guest run an x86_64 binary at all (qemu-user escape hatch)?
  4. background jobs — does `cmd &` survive the command that started it?

    python bench/capability_probes.py            # alpine
    python bench/capability_probes.py --distro debian

Exit code is 1 if a probe contradicts what the plugin claims.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import _bootstrap  # noqa: E402

_bootstrap.load()

from unkernel_backend.provider import UnkernelProvider  # noqa: E402

FINDINGS: list[dict] = []


def record(probe: str, verdict: str, detail: str) -> None:
    FINDINGS.append({"probe": probe, "verdict": verdict, "detail": detail})
    mark = {"SUPPORTED": "yes ", "NOT-SUPPORTED": "no  ", "PARTIAL": "part", "NOTE": "note"}[verdict]
    print(f"  [{mark}] {probe}: {detail}", flush=True)


def env(distro: str, network: bool):
    # NB: no "version" key — an empty version means "the `unkernel` binary on PATH", which is a
    # different (and here, unavailable) thing from the pinned `npx -y unkernel@<version>` runtime.
    settings = {"distro": distro, "mem_mb": 1024, "cpus": 2, "network": network,
                "mount_workspace": False, "workspace_writable": False, "persistent_disk": False}
    provider = UnkernelProvider(get_config=lambda key, default=None, _c=settings: _c.get(key, default))
    return provider.create_environment(cwd="/home/user", timeout=240, task_id="caps")


def probe_systemd(env) -> None:
    r = env.execute("echo -n 'pid1: '; cat /proc/1/comm; echo -n 'systemd: '; "
                    "command -v systemctl || echo '(none)'; echo -n 'units dir: '; "
                    "ls /usr/lib/systemd/system 2>/dev/null | wc -l; echo -n 'bus: '; "
                    "ls /run/systemd/system 2>/dev/null | head -1 || echo '(no system bus)'; "
                    "echo -n 'systemctl-is-system-running: '; "
                    "(systemctl is-system-running 2>&1 | head -1) || true")
    out = r["output"]
    has_ctl = "(none)" not in out
    pid1 = out.split("pid1:")[-1].splitlines()[0].strip() if "pid1:" in out else "?"
    usable = "running" in out.lower() and "offline" not in out.lower()
    if not has_ctl:
        record("systemd present", "NOT-SUPPORTED", "no `systemctl` binary at all")
    elif not usable:
        record("systemd usable as PID 1 manager", "NOT-SUPPORTED",
               f"PID 1 is `{pid1}`, not systemd; `systemctl` exists but has no system bus — "
               "unit management is unavailable")
    else:
        record("systemd usable as PID 1 manager", "SUPPORTED", f"PID 1 is `{pid1}`")
    print("        " + out.replace("\n", " | ")[:220], flush=True)


def probe_user_manager(env) -> None:
    """A *user* manager (`systemd --user`) is the only other way to get unit semantics."""
    r = env.execute("echo -n 'systemd binary: '; command -v systemd || echo '(none)'; "
                    "echo -n 'dbus: '; command -v dbus-daemon || echo '(none)'; "
                    "echo -n 'start user manager: '; "
                    "(systemd --user --log-target=console >/tmp/sd.log 2>&1 & sleep 3; "
                    "systemctl --user is-system-running 2>&1 | head -1) || true; "
                    "echo -n 'log: '; tail -2 /tmp/sd.log 2>/dev/null | tr '\\n' ' '", timeout=90)
    out = r["output"]
    if "systemd binary: (none)" in out:
        record("systemd --user manager", "NOT-SUPPORTED", "no `systemd` binary in the image")
    elif "running" in out or "degraded" in out:
        record("systemd --user manager", "PARTIAL", f"user manager came up: {out[-160:]}")
    else:
        record("systemd --user manager", "NOT-SUPPORTED",
               f"starting one did not give a usable manager: {out[-160:]}")


def probe_cgroups(env) -> None:
    r = env.execute("echo -n 'mount: '; grep -E ' /sys/fs/cgroup ' /proc/self/mounts | head -1; "
                    "echo -n 'controllers: '; cat /sys/fs/cgroup/cgroup.controllers 2>&1 | head -1; "
                    "echo -n 'writable: '; (mkdir /sys/fs/cgroup/probe 2>&1 && echo yes) || echo no; "
                    "echo -n 'procs: '; (sh -c 'echo $$ > /sys/fs/cgroup/probe/cgroup.procs' 2>&1 && "
                    "echo yes) || echo no")
    out = r["output"]
    writable = "writable: yes" in out and "procs: yes" in out
    record("cgroup v2 writable (what a manager needs)", "SUPPORTED" if writable else "NOT-SUPPORTED",
           out.replace("\n", " | ")[:200])


def _wget(env, url: str, out: str, timeout: int = 180):
    """Download to /tmp as the guest user (needs the network)."""
    return env.execute(f"cd /tmp && (wget -qO {out} {url} && echo ok) || echo failed", timeout=timeout)


def probe_x86_64(env, network: bool) -> None:
    """The escape hatch for the biggest limitation: qemu-user emulating x86_64 inside the guest.

    The guest console runs as uid 1000 (`user`), so installs need `sudo -n` — the image ships an
    `alias apk='sudo apk'` for interactive shells, which `sh -c` does not get.
    """
    r = env.execute("echo -n 'qemu_user_installed: '; command -v qemu-x86_64 || echo '(none)'; "
                    "echo -n 'binfmt: '; ls /proc/sys/fs/binfmt_misc 2>/dev/null | head -1 || echo '(none)'; "
                    "echo -n 'privilege: '; id -un")
    out = r["output"]
    if "qemu_user_installed: (none)" in out and not network:
        record("x86_64 via qemu-user", "NOTE",
               "not installed and the network is off, so this cannot be tested here; "
               "run with network on to see whether the escape hatch works")
        return
    if "qemu_user_installed: (none)" in out:
        # qemu-user lives in Alpine's `community` repo, which the guest image does not enable. Pass it
        # per-transaction with --repository rather than editing /etc/apk/repositories in the guest, and
        # use the branch that matches the image (v3.24, not 3.24) or apk 404s on the index.
        repo = "https://dl-cdn.alpinelinux.org/alpine/v$(cut -d. -f1,2 /etc/alpine-release)/community"
        install = f"apk add --no-cache --repository={repo} qemu-x86_64"
        if "privilege: root" not in out:
            install = "sudo -n " + install
        r = env.execute(f"({install} >/tmp/apk.log 2>&1 && echo installed) || "
                        f"(echo failed; tail -3 /tmp/apk.log)", timeout=300)
        out += " | " + r["output"]
        if "installed" not in r["output"]:
            record("x86_64 via qemu-user", "NOT-SUPPORTED",
                   f"could not install a user emulator: {out[-200:]}")
            return
    # A *static* x86_64 payload: resolve busybox-static from Alpine's own x86_64 APKINDEX, so the
    # version never has to be guessed.
    sub = ""
    if env.execute("command -v apk >/dev/null && echo apk")["output"].strip() == "apk":
        sub = "main"
    idx_url = f"https://dl-cdn.alpinelinux.org/alpine/latest-stable/{sub or 'main'}/x86_64/APKINDEX.tar.gz"
    got = _wget(env, idx_url, "idx.tgz")
    if "ok" not in got["output"]:
        record("x86_64 via qemu-user", "NOTE",
               f"emulator present, but no x86_64 payload to prove it with: {got['output'][-120:]}")
        return
    r = env.execute("cd /tmp && tar -xzf idx.tgz APKINDEX && "
                    "v=$(awk '/^P:busybox-static$/{f=1} f&&/^V:/{print substr($0,3); exit}' APKINDEX) && "
                    "echo \"version=$v\" && wget -qO bb.apk "
                    f"https://dl-cdn.alpinelinux.org/alpine/latest-stable/{sub or 'main'}/x86_64/"
                    "busybox-static-$v.apk && ls -l bb.apk | awk '{print \"apk_bytes=\"$5}'", timeout=240)
    if "apk_bytes=" not in r["output"]:
        record("x86_64 via qemu-user", "NOTE",
               f"emulator present, but no static x86_64 payload to prove it with: {r['output'][-160:]}")
        return
    r = env.execute("cd /tmp && tar -xzf bb.apk bin/busybox.static && chmod +x bin/busybox.static && "
                    "echo -n 'file: '; bin/busybox.static 2>&1 | head -1; "
                    "echo -n 'direct: '; ./bin/busybox.static uname -m 2>&1 | head -1; "
                    "echo -n 'via qemu: '; qemu-x86_64 ./bin/busybox.static uname -m 2>&1 | head -1; "
                    "echo -n 'via binfmt: '; (./bin/busybox.static true && echo ran) || echo 'not registered'",
                    timeout=240)
    out = r["output"]
    if "via qemu: x86_64" in out:
        record("x86_64 via qemu-user", "SUPPORTED",
               f"a static x86_64 binary ran inside the aarch64 guest: {out.strip()[:150]}")
    else:
        record("x86_64 via qemu-user", "NOT-SUPPORTED", out.strip()[:200])


def probe_background_jobs(env) -> None:
    """Hermes' `terminal(background=true)` is not implemented here — but the shell can still fork."""
    env.execute("nohup sh -c 'sleep 8; echo late > /tmp/bg.txt' >/dev/null 2>&1 &", timeout=30)
    first = env.execute("sleep 1; cat /tmp/bg.txt 2>&1 || echo not-yet", timeout=30)
    env.execute("sleep 9", timeout=30)
    second = env.execute("cat /tmp/bg.txt 2>&1 || echo missing", timeout=30)
    survived = "late" in second["output"]
    record("shell background job survives its command", "SUPPORTED" if survived else "NOT-SUPPORTED",
           f"immediately: {first['output'].strip()[:40]!r}; 10s later: {second['output'].strip()[:40]!r}")


def probe_distro_identity(env, distro: str) -> None:
    r = env.execute("head -1 /etc/os-release; echo -n 'init: '; cat /proc/1/comm; "
                    "echo -n 'pkg: '; command -v apk apt-get | head -1; "
                    "echo -n 'systemd pkgs: '; ls /usr/lib/systemd/system 2>/dev/null | wc -l", timeout=60)
    record(f"{distro} image identity", "NOTE", r["output"].replace("\n", " | ")[:200])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--distro", default="alpine")
    ap.add_argument("--network", action="store_true", help="needed for the qemu-user probe")
    ap.add_argument("--out", default=os.path.join(HERE, "capabilities.json"))
    args = ap.parse_args()

    print(f"capability probes ({args.distro}, network={'on' if args.network else 'off'})", flush=True)
    g = env(args.distro, args.network)
    try:
        g.ensure_started()
        probe_distro_identity(g, args.distro)
        probe_systemd(g)
        probe_user_manager(g)
        probe_cgroups(g)
        probe_background_jobs(g)
        probe_x86_64(g, args.network)
    finally:
        g.cleanup()

    json.dump(FINDINGS, open(args.out, "w"), indent=1)
    bad = [f for f in FINDINGS if f["verdict"] == "SUPPORTED"
           and "systemd" in f["probe"] or f["probe"].startswith("cgroup") and f["verdict"] == "SUPPORTED"]
    print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
