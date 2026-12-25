"""A stand-in for host.mjs: the same JSON-line protocol, with programs run on this machine.

Tests use it to drive :class:`GuestHost` and Hermes's shell machinery without booting a guest.
The config line may carry test switches: ``fail_boot`` (report a boot error), ``boot_delay``
(seconds before ready), ``never_ready``, and the extra op ``crash`` exits the host abruptly.
"""

from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
import threading
import time

out_lock = threading.Lock()
procs: dict[int, dict] = {}


def send(event: dict) -> None:
    with out_lock:
        sys.stdout.write(json.dumps(event) + "\n")
        sys.stdout.flush()


def run(req: dict) -> None:
    ident = req["id"]
    try:
        proc = subprocess.Popen(req["argv"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
        send({"ev": "error", "id": ident, "message": f"ENOENT: {exc}"})
        return
    gate = threading.Event()
    gate.set()
    procs[ident] = {"proc": proc, "gate": gate}

    def feed() -> None:
        try:
            if req.get("stdin"):
                proc.stdin.write(base64.b64decode(req["stdin"]))
            proc.stdin.close()
        except OSError:
            pass

    threading.Thread(target=feed, daemon=True).start()
    fd = proc.stdout.fileno()
    while True:
        gate.wait()
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        send({"ev": "out", "id": ident, "data": base64.b64encode(chunk).decode()})
    code = proc.wait()
    procs.pop(ident, None)
    if code < 0:
        send({"ev": "exit", "id": ident, "code": None, "signal": -code})
    else:
        send({"ev": "exit", "id": ident, "code": code, "signal": None})


def main() -> None:
    config = json.loads(sys.stdin.readline())
    sys.stderr.write(f"[fake-host] config keys: {sorted(config)}\n")
    sys.stderr.flush()
    if config.get("fail_boot"):
        send({"ev": "error", "message": f"boot failed: {config['fail_boot']}"})
        sys.exit(1)
    if config.get("never_ready"):
        time.sleep(3600)
    time.sleep(float(config.get("boot_delay") or 0))
    send({"ev": "ready", "ms": 1})
    for line in sys.stdin:
        req = json.loads(line)
        op = req.get("op")
        if op == "spawn":
            threading.Thread(target=run, args=(req,), daemon=True).start()
        elif op == "kill":
            entry = procs.get(req["id"])
            if entry:
                try:
                    os.killpg(entry["proc"].pid, signal.SIGKILL)
                except OSError:
                    pass
                entry["gate"].set()
        elif op == "pause":
            entry = procs.get(req["id"])
            if entry:
                entry["gate"].clear()
        elif op == "resume":
            entry = procs.get(req["id"])
            if entry:
                entry["gate"].set()
        elif op == "crash":
            os._exit(3)
        elif op == "shutdown":
            break
    for entry in list(procs.values()):
        try:
            os.killpg(entry["proc"].pid, signal.SIGKILL)
        except OSError:
            pass


if __name__ == "__main__":
    main()
