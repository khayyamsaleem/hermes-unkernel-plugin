#!/usr/bin/env python3
"""Hermetic fake SDK bridge for fast unit tests of UnkernelSdkEnvironment."""

from __future__ import annotations

import base64
import json
import sys
import time


def send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main() -> None:
    boot_cfg = {}
    procs: dict[str, dict] = {}
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        req_id = msg.get("id")
        op = msg.get("op")
        if op == "boot":
            boot_cfg = msg
            send({"id": req_id, "ok": True, "result": {"booted": True, "cfg": boot_cfg}})
        elif op == "exec":
            cmd = str(msg.get("command", ""))
            if cmd.startswith("SLEEP:"):
                time.sleep(float(cmd.split(":", 1)[1]))
                send({"id": req_id, "ok": True, "result": {"output": "woke", "exit_code": 0}})
            elif cmd == "SHOW_CWD":
                send({"id": req_id, "ok": True, "result": {"output": msg.get("cwd", ""), "exit_code": 0}})
            elif cmd == "SHOW_BOOT":
                send({"id": req_id, "ok": True, "result": {"output": json.dumps(boot_cfg), "exit_code": 0}})
            elif cmd.startswith("EXIT:"):
                code = int(cmd.split(":", 1)[1])
                send({"id": req_id, "ok": True, "result": {"output": f"rc={code}", "exit_code": code}})
            elif cmd == "DIE":
                sys.exit(1)
            else:
                send({"id": req_id, "ok": True, "result": {"output": f"ran:{cmd}", "exit_code": 0}})
        elif op == "spawn":
            name = msg["name"]
            procs[name] = {"argv": msg.get("argv", []), "alive": True}
            send({"id": req_id, "ok": True, "result": {"name": name}})
            send({
                "event": "proc_data",
                "name": name,
                "stream": "stdout",
                "data_b64": base64.b64encode(b"ready\n").decode("ascii"),
            })
        elif op == "proc_stdin":
            name = msg["name"]
            if msg.get("data_b64") and name in procs:
                data = base64.b64decode(msg["data_b64"])
                send({
                    "event": "proc_data",
                    "name": name,
                    "stream": "stdout",
                    "data_b64": base64.b64encode(b"echo:" + data).decode("ascii"),
                })
            if msg.get("eof") and name in procs:
                procs.pop(name, None)
                send({"event": "proc_exit", "name": name, "code": 0, "signal": None})
            send({"id": req_id, "ok": True, "result": {"ok": True}})
        elif op == "proc_kill":
            name = msg["name"]
            existed = procs.pop(name, None) is not None
            if existed:
                send({"event": "proc_exit", "name": name, "code": -15, "signal": "SIGTERM"})
            send({"id": req_id, "ok": True, "result": {"stopped": existed}})
        elif op == "shutdown":
            send({"id": req_id, "ok": True, "result": {"stopped": True}})
            return
        else:
            send({"id": req_id, "ok": False, "error": f"unknown op {op}"})


if __name__ == "__main__":
    main()
