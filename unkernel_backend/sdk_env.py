"""Node SDK-backed unkernel environment: structured exec, spawn, and egress-filtered networking.

Drives ``sdk_bridge.mjs`` over newline-delimited JSON-RPC so commands run via ``vm.exec()``
(concurrent, structured stdout/stderr/exit_code, no tty echo or prompt parsing) and long-lived
processes run via ``vm.spawn()`` with real byte pipes for Hermes's ``start_process`` /
``attach_process`` / ``stop_process`` contract.
"""

from __future__ import annotations

import atexit
import base64
import contextlib
import json
import logging
import os
import posixpath
import re
import subprocess
import threading
import uuid
from typing import Any, Optional

from .unkernel_env import (
    DEFAULT_GUEST_HOME,
    GUEST_WORKSPACE,
    READY_TIMEOUT,
    TRUNCATION_NOTE,
    _safe_disk_id,
    child_env,
)

logger = logging.getLogger(__name__)

BRIDGE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sdk_bridge.mjs")


from dataclasses import dataclass


@dataclass(frozen=True)
class ProcessRef:
    """Duck-typed process handle matching Hermes's ProcessRef shape without private core imports."""

    scope_key: str
    name: str


@dataclass
class ProcessStream:
    """Duck-typed stdio stream handle matching Hermes's ProcessStream shape."""

    ref: ProcessRef
    stdin: Any
    stdout: Any
    poll: Any


def _make_process_stream(name: str, stdin_fh: Any, stdout_fh: Any, poll_fn: Any) -> ProcessStream:
    return ProcessStream(ref=ProcessRef("", name), stdin=stdin_fh, stdout=stdout_fh, poll=poll_fn)


class _SpawnedProcess:
    """Bridges a guest ``vm.spawn()`` session onto local OS pipes (stdin/stdout) + poll()."""

    def __init__(self, env: "UnkernelSdkEnvironment", name: str) -> None:
        self._env = env
        self.name = name
        self._exit_code: int | None = None
        self._lock = threading.Lock()
        self._closed = False

        # Host writes to stdin_w -> pump reads stdin_r and forwards proc_stdin RPCs to bridge.
        stdin_r, stdin_w = os.pipe()
        # Bridge emits proc_data -> env writes stdout_w -> host reads stdout_r.
        stdout_r, stdout_w = os.pipe()
        self._stdin_r = os.fdopen(stdin_r, "rb", buffering=0)
        self.stdin = os.fdopen(stdin_w, "wb", buffering=0)
        self.stdout = os.fdopen(stdout_r, "rb", buffering=0)
        self._stdout_w = os.fdopen(stdout_w, "wb", buffering=0)
        self._stdin_thread = threading.Thread(target=self._pump_stdin, daemon=True)
        self._stdin_thread.start()

    def _pump_stdin(self) -> None:
        try:
            while True:
                chunk = self._stdin_r.read(65536)
                if not chunk:
                    with contextlib.suppress(Exception):
                        self._env._rpc({"op": "proc_stdin", "name": self.name, "eof": True}, timeout=5)
                    return
                self._env._rpc({
                    "op": "proc_stdin",
                    "name": self.name,
                    "data_b64": base64.b64encode(chunk).decode("ascii"),
                }, timeout=15)
        except Exception:
            return
        finally:
            with contextlib.suppress(OSError):
                self._stdin_r.close()

    def push_output(self, data: bytes) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._stdout_w.write(data)
            except OSError:
                pass

    def mark_exited(self, code: int | None) -> None:
        with self._lock:
            if self._exit_code is None:
                self._exit_code = 0 if code is None else int(code)
            if not self._closed:
                self._closed = True
                with contextlib.suppress(OSError):
                    self._stdout_w.close()

    def poll(self) -> int | None:
        with self._lock:
            return self._exit_code

    def close_local(self) -> None:
        self.mark_exited(self._exit_code if self._exit_code is not None else -9)
        for fh in (self.stdin, self.stdout):
            with contextlib.suppress(OSError):
                fh.close()


class UnkernelSdkEnvironment:
    """Hermes terminal environment backed by ``sdk_bridge.mjs`` (``vm.exec`` + ``vm.spawn``)."""

    uses_host_filesystem = False
    cleanup_stops_processes = True

    def __init__(self, *, bridge_argv: list[str], cwd: str, timeout: int, task_id: str,
                 distro: str, mem_mb: int, cpus: int, network: bool,
                 allow_host_loopback: bool = False, allow_private_net: bool = False,
                 allowed_hosts: str = "", mount_workspace: bool = True,
                 workspace_writable: bool = False, persistent_disk: bool = False,
                 workspace: str = "", sandbox_dir: str = "", **_ignored: Any) -> None:
        self._bridge_argv = list(bridge_argv)
        self._home = DEFAULT_GUEST_HOME
        self.timeout = int(timeout or 120)
        self.task_id = task_id
        self._distro = distro
        self._mem_mb = int(mem_mb)
        self._cpus = int(cpus)
        self._network = bool(network)
        self._allow_host_loopback = bool(allow_host_loopback)
        self._allow_private_net = bool(allow_private_net)
        self._allowed_hosts = str(allowed_hosts or "").strip()
        self._mount = bool(mount_workspace)
        self._writable = bool(workspace_writable)
        self._persistent = bool(persistent_disk)
        self._workspace = os.fspath(workspace) if workspace else ""
        self._sandbox_dir = os.fspath(sandbox_dir) if sandbox_dir else ""
        self.cwd = self._guest_path(os.fspath(cwd) if cwd else "") or self._home

        self._proc: subprocess.Popen | None = None
        self._booted = False
        self._boot_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._stderr_tail: list[str] = []
        self._procs_lock = threading.Lock()
        self._procs: dict[str, _SpawnedProcess] = {}
        atexit.register(self.cleanup)

    def _guest_path(self, path: str) -> str:
        if not path or path == "~":
            return ""
        if posixpath.isabs(path):
            if self._mount and self._workspace and path.startswith(self._workspace):
                rest = path[len(self._workspace):].lstrip("/")
                return posixpath.join(GUEST_WORKSPACE, rest) if rest else GUEST_WORKSPACE
            return path
        return posixpath.join(self._home, path)

    def _boot_payload(self) -> dict[str, Any]:
        data_path = ""
        if self._persistent:
            if not self._sandbox_dir:
                raise ValueError("persistent_disk=True requires a non-empty sandbox_dir")
            os.makedirs(self._sandbox_dir, exist_ok=True)
            data_path = os.path.join(self._sandbox_dir, f"{_safe_disk_id(self.task_id)}.img")
        return {
            "op": "boot",
            "distro": self._distro,
            "mem_mb": self._mem_mb,
            "cpus": self._cpus,
            "network": self._network,
            "allow_host_loopback": self._allow_host_loopback,
            "allow_private_net": self._allow_private_net,
            "allowed_hosts": self._allowed_hosts,
            "mount_workspace": self._mount,
            "workspace": self._workspace,
            "guest_workspace": GUEST_WORKSPACE,
            "workspace_writable": self._writable,
            "persistent_disk": self._persistent,
            "data_path": data_path,
        }

    # ---- lifecycle & RPC -------------------------------------------------

    def ensure_started(self) -> None:
        with self._boot_lock:
            if self._booted and self._proc is not None and self._proc.poll() is None:
                return
            self._kill_bridge()
            self._stderr_tail.clear()
            self._proc = subprocess.Popen(
                self._bridge_argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_env(),
            )
            threading.Thread(target=self._read_stdout, args=(self._proc,), daemon=True).start()
            threading.Thread(target=self._read_stderr, args=(self._proc,), daemon=True).start()
            try:
                self._rpc(self._boot_payload(), timeout=READY_TIMEOUT)
            except Exception:
                self._kill_bridge()
                raise
            self._booted = True

    def _read_stdout(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                event = msg.get("event")
                if event == "proc_data":
                    name = msg.get("name", "")
                    with self._procs_lock:
                        sp = self._procs.get(name)
                    if sp is not None:
                        data = base64.b64decode(msg.get("data_b64", ""))
                        sp.push_output(data)
                elif event == "proc_exit":
                    name = msg.get("name", "")
                    with self._procs_lock:
                        sp = self._procs.get(name)
                    if sp is not None:
                        sp.mark_exited(msg.get("code"))
                else:
                    req_id = msg.get("id")
                    with self._pending_lock:
                        slot = self._pending.pop(req_id, None)
                    if slot is not None:
                        ev, box = slot
                        box.update(msg)
                        ev.set()
        finally:
            self._fail_pending("unkernel SDK bridge exited unexpectedly")

    def _read_stderr(self, proc: subprocess.Popen) -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                self._stderr_tail.append(line)
                if len(self._stderr_tail) > 40:
                    del self._stderr_tail[:-40]

    def _fail_pending(self, reason: str) -> None:
        with self._pending_lock:
            items = list(self._pending.values())
            self._pending.clear()
        for ev, box in items:
            box.update({"ok": False, "error": reason})
            ev.set()
        with self._procs_lock:
            procs = list(self._procs.values())
        for sp in procs:
            sp.mark_exited(-9)

    def _rpc(self, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            raise RuntimeError("unkernel SDK bridge is not running")
        req_id = uuid.uuid4().hex[:12]
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._pending_lock:
            self._pending[req_id] = (ev, box)
        wire = (json.dumps({"id": req_id, **payload}) + "\n").encode("utf-8")
        try:
            with self._write_lock:
                proc.stdin.write(wire)
                proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise RuntimeError(f"unkernel SDK bridge write failed: {exc}") from exc
        if not ev.wait(timeout=timeout):
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"SDK bridge op {payload.get('op')!r} timed out after {timeout:.0f}s")
        if not box.get("ok"):
            tail = "\n".join(self._stderr_tail[-10:])
            detail = f"{box.get('error', 'unknown error')}"
            if tail:
                detail = f"{detail}\n{tail}"
            raise RuntimeError(detail)
        return box.get("result") or {}

    def _kill_bridge(self) -> None:
        self._booted = False
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        except Exception:
            pass
        finally:
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    with contextlib.suppress(OSError):
                        pipe.close()

    # ---- execution contract ----------------------------------------------

    def execute(self, command: str, cwd: str = "", timeout: int | None = None, **kwargs: Any) -> dict:
        """Run *command* via ``vm.exec()`` and return ``{"output", "exit_code"}``."""
        try:
            self.ensure_started()
        except Exception as exc:
            return {"output": f"unkernel: {exc}", "exit_code": 125}

        effective_timeout = float(timeout or self.timeout)
        where = self._guest_path(cwd) if cwd else self.cwd
        try:
            res = self._rpc(
                {
                    "op": "exec",
                    "command": command,
                    "cwd": where,
                    "timeout_ms": int(effective_timeout * 1000),
                },
                timeout=effective_timeout + 15.0,
            )
        except TimeoutError:
            self._kill_bridge()
            return {"output": "[command exceeded its timeout; the guest was restarted]", "exit_code": 124}
        except Exception as exc:
            if self._proc is None or self._proc.poll() is not None:
                self._kill_bridge()
                return {
                    "output": f"unkernel: guest process died ({exc}); it will be restarted on the next command",
                    "exit_code": 137,
                }
            return {"output": f"unkernel: {exc}", "exit_code": 1}

        code = int(res.get("exit_code", 0))
        output = str(res.get("output", "")).rstrip("\r\n")
        if res.get("truncated"):
            output += TRUNCATION_NOTE

        if cwd:
            self.cwd = where
        elif code == 0:
            moved = re.match(r"\s*cd\s+(?P<path>[^\s;&|]+)\s*(?:&&|;|\|\||$)", command)
            if moved:
                target = moved.group("path").strip("'\"")
                if target.startswith("/"):
                    self.cwd = posixpath.normpath(target)
                elif target and target != "-":
                    self.cwd = posixpath.normpath(posixpath.join(self.cwd, target))

        return {"output": output, "exit_code": code}

    # ---- long-lived processes (Hermes start_process / attach_process / stop_process) ----

    def start_process(self, name: str, argv: list[str], *, child_env: Optional[dict] = None,
                      scope: Any = None) -> Any:
        """Start *argv* inside the guest via ``vm.spawn()`` with open stdin/stdout byte pipes."""
        self.ensure_started()
        with self._procs_lock:
            existing = self._procs.get(name)
            if existing is not None and existing.poll() is None:
                raise ValueError(f"a long-lived process named {name!r} is already running; attach to it")
            sp = _SpawnedProcess(self, name)
            self._procs[name] = sp
        try:
            self._rpc(
                {
                    "op": "spawn",
                    "name": name,
                    "argv": [str(a) for a in argv],
                    "cwd": self.cwd,
                    "env": {str(k): str(v) for k, v in child_env.items()} if child_env else None,
                },
                timeout=30.0,
            )
        except Exception:
            with self._procs_lock:
                self._procs.pop(name, None)
            sp.close_local()
            raise
        return _make_process_stream(name, sp.stdin, sp.stdout, sp.poll)

    def attach_process(self, name: str, *, scope: Any = None) -> Optional[Any]:
        with self._procs_lock:
            sp = self._procs.get(name)
        if sp is None or sp.poll() is not None:
            return None
        return _make_process_stream(name, sp.stdin, sp.stdout, sp.poll)

    def stop_process(self, name: str, *, scope: Any = None) -> bool:
        with self._procs_lock:
            sp = self._procs.pop(name, None)
        if sp is None:
            return False
        was_running = sp.poll() is None
        with contextlib.suppress(Exception):
            self._rpc({"op": "proc_kill", "name": name, "signal": "SIGTERM"}, timeout=10.0)
        sp.close_local()
        return was_running

    def stop_all_processes(self, *, scope: Any = None) -> None:
        with self._procs_lock:
            names = list(self._procs.keys())
        for name in names:
            self.stop_process(name, scope=scope)

    def get_temp_dir(self) -> str:
        return "/tmp"

    def cleanup(self) -> None:
        self.stop_all_processes()
        if self._proc is not None and self._proc.poll() is None:
            with contextlib.suppress(Exception):
                self._rpc({"op": "shutdown"}, timeout=10.0)
        self._kill_bridge()
