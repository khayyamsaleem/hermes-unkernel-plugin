"""The plugin's side of ``host.mjs``: one Node host per environment, one process handle per command.

:class:`GuestHost` starts ``node host.mjs`` (under Node's permission model by default), hands it
the boot configuration and turns its JSON-line events into :class:`GuestProcess` handles. A
handle is what Hermes's ``ScriptBackend.start`` returns: ``poll``/``wait``/``kill``/``returncode``
and a ``stdout`` that is a real pipe, so Hermes's own drain loop (``select`` on the descriptor)
reads it like any subprocess.

Two rules keep a handle honest:

* **Exit is reported only after the output.** ``poll()`` stays ``None`` until every byte the guest
  sent has been written into the pipe and its write end closed; Hermes stops draining shortly
  after a process exits, so reporting the exit first would drop the tail of the output.
* **No ``pid``.** On a wedged wait Hermes kills ``proc.pid``'s process tree *on this host*; a guest
  pid there would name an unrelated host process. The handle has no such attribute.
"""

from __future__ import annotations

import base64
import collections
import itertools
import json
import logging
import os
import signal
import subprocess
import threading
import time
from collections.abc import Mapping

logger = logging.getLogger(__name__)

#: Seconds to wait for the guest to answer after the host starts (image verification and boot).
READY_TIMEOUT = 180.0
#: Output queued for Hermes beyond this pauses the guest program (vsock credit stops it writing);
#: draining below LOW_WATER resumes it. Memory stays bounded whatever the program prints.
HIGH_WATER = 1 << 20
LOW_WATER = 256 << 10
#: A program the guest could not start, or one cut off because the guest went away.
FAILED_TO_START = 125
LOST = 137

#: The Node child's whole environment: Hermes's API keys and tokens never reach it.
_CHILD_ENV_ALLOWLIST = frozenset({"PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE"})


def child_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """PATH, HOME, user and locale only."""
    env = os.environ if source is None else source
    return {k: v for k, v in env.items() if k in _CHILD_ENV_ALLOWLIST}


class GuestError(RuntimeError):
    """The guest could not be booted, or is gone."""


class GuestProcess:
    """A program running in the guest, shaped like Hermes's ``ProcessHandle``."""

    def __init__(self, host: "GuestHost", ident: int) -> None:
        self._host = host
        self._id = ident
        read_fd, self._write_fd = os.pipe()
        self._stdout = os.fdopen(read_fd, "rb", buffering=0)
        self._cv = threading.Condition()
        self._chunks: collections.deque[bytes] = collections.deque()
        self._queued = 0
        self._paused = False
        self._discard = False
        self._exit: int | None = None
        self._returncode: int | None = None
        self._finished = threading.Event()
        threading.Thread(target=self._write_loop, name=f"unkernel-out-{ident}", daemon=True).start()

    # ---- fed by the host's reader thread ----------------------------------------------------

    def _feed(self, data: bytes) -> None:
        if not data:
            return
        with self._cv:
            if self._discard or self._exit is not None:
                return
            self._chunks.append(data)
            self._queued += len(data)
            pause = not self._paused and self._queued > HIGH_WATER
            if pause:
                self._paused = True
            self._cv.notify()
        if pause:
            self._host._send({"op": "pause", "id": self._id})

    def _ended(self, code: int) -> None:
        with self._cv:
            if self._exit is None:
                self._exit = code
            self._cv.notify()

    def _write_loop(self) -> None:
        while True:
            with self._cv:
                while not self._chunks and self._exit is None:
                    self._cv.wait()
                if not self._chunks:
                    break
                chunk = self._chunks.popleft()
            try:
                view = memoryview(chunk)
                while view:
                    view = view[os.write(self._write_fd, view):]
            except OSError:
                # Hermes closed its end (it stopped reading): drop the rest, never stall the guest.
                with self._cv:
                    self._discard = True
                    self._chunks.clear()
                    self._queued = 0
                    resume = self._paused
                    self._paused = False
                if resume:
                    self._host._send({"op": "resume", "id": self._id})
                continue
            with self._cv:
                self._queued -= len(chunk)
                resume = self._paused and self._queued < LOW_WATER
                if resume:
                    self._paused = False
            if resume:
                self._host._send({"op": "resume", "id": self._id})
        try:
            os.close(self._write_fd)
        except OSError:
            pass
        self._returncode = self._exit
        self._finished.set()

    # ---- ProcessHandle ------------------------------------------------------------------------

    @property
    def stdout(self):
        return self._stdout

    @property
    def returncode(self) -> int | None:
        return self._returncode

    def poll(self) -> int | None:
        return self._returncode if self._finished.is_set() else None

    def wait(self, timeout: float | None = None) -> int:
        if not self._finished.wait(timeout):
            raise subprocess.TimeoutExpired("unkernel guest program", timeout)
        return self._returncode  # type: ignore[return-value]

    def kill(self) -> None:
        if not self._finished.is_set():
            self._host._send({"op": "kill", "id": self._id})


class GuestHost:
    """One ``node host.mjs`` process and the guest it boots."""

    def __init__(self, argv: list[str], config: dict, *, ready_timeout: float = READY_TIMEOUT,
                 env: Mapping[str, str] | None = None) -> None:
        self._argv = list(argv)
        self._config = dict(config)
        self._ready_timeout = ready_timeout
        self._env = dict(env) if env is not None else child_env()
        self._proc: subprocess.Popen | None = None
        self._ids = itertools.count(1)
        self._procs: dict[int, GuestProcess] = {}
        self._procs_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._ready = threading.Event()
        self._boot_error: str | None = None
        self._down: str | None = None
        self._dead = False
        self._log_tail: collections.deque[str] = collections.deque(maxlen=40)
        self.boot_ms: int | None = None

    # ---- lifecycle ------------------------------------------------------------------------------

    def start(self) -> None:
        """Start the host and wait until the guest answers; raise :class:`GuestError` if it does not."""
        try:
            self._proc = subprocess.Popen(
                self._argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=self._env, close_fds=True,
                # Its own session: a Ctrl-C meant for Hermes's terminal must not take the guest down
                # in the middle of Hermes handling the interrupt itself. It still never outlives
                # this process: host.mjs shuts down when its stdin (our pipe) reaches EOF.
                start_new_session=True,
            )
        except OSError as exc:
            raise GuestError(f"cannot start node: {exc}") from exc
        threading.Thread(target=self._read_events, name="unkernel-events", daemon=True).start()
        threading.Thread(target=self._read_logs, name="unkernel-logs", daemon=True).start()
        self._send(self._config)
        if not self._ready.wait(self._ready_timeout):
            self.close(force=True)
            raise GuestError(f"the unkernel guest did not come up within {self._ready_timeout:.0f}s"
                             f"{self._tail_note()}")
        if self._boot_error is not None:
            self.close(force=True)
            raise GuestError(f"{self._boot_error}{self._tail_note()}")

    def alive(self) -> bool:
        return (self._proc is not None and self._proc.poll() is None and not self._dead
                and self._down is None)

    def close(self, *, force: bool = False) -> None:
        """Power the guest off (the host stops its kernel), or kill the host's process group."""
        proc = self._proc
        if proc is None:
            return
        if not force and proc.poll() is None:
            self._send({"op": "shutdown"})
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                force = True
        if force and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        self._dead = True

    # ---- programs -------------------------------------------------------------------------------

    def spawn(self, argv: list[str], stdin: str | bytes | None = None) -> GuestProcess:
        ident = next(self._ids)
        handle = GuestProcess(self, ident)
        if not self.alive():
            handle._feed(f"unkernel: the guest is not running ({self._down or 'stopped'})\n".encode())
            handle._ended(LOST)
            return handle
        with self._procs_lock:
            self._procs[ident] = handle
        request: dict = {"op": "spawn", "id": ident, "argv": list(argv)}
        if stdin is not None:
            raw = stdin.encode("utf-8") if isinstance(stdin, str) else bytes(stdin)
            request["stdin"] = base64.b64encode(raw).decode("ascii")
        if not self._send(request):
            with self._procs_lock:
                self._procs.pop(ident, None)
            handle._feed(b"unkernel: the guest host is gone\n")
            handle._ended(LOST)
        return handle

    # ---- plumbing -------------------------------------------------------------------------------

    def _send(self, message: dict) -> bool:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return False
        line = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        with self._send_lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
                return True
            except (OSError, ValueError):
                self._dead = True
                return False

    def _take(self, ident) -> GuestProcess | None:
        with self._procs_lock:
            return self._procs.pop(ident, None)

    def _read_events(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        try:
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                kind = event.get("ev")
                ident = event.get("id")
                if kind == "out":
                    with self._procs_lock:
                        handle = self._procs.get(ident)
                    if handle is not None:
                        handle._feed(base64.b64decode(event.get("data") or ""))
                elif kind == "exit":
                    handle = self._take(ident)
                    if handle is not None:
                        code = event.get("code")
                        if code is None:  # killed by a signal: the shell's 128+n convention
                            code = 128 + int(event.get("signal") or 9)
                        if event.get("lost"):
                            handle._feed(b"\n[the guest dropped this program's session]\n")
                        handle._ended(int(code))
                elif kind == "error" and ident is not None:
                    handle = self._take(ident)
                    if handle is not None:
                        handle._feed(f"unkernel: {event.get('message', 'spawn failed')}\n".encode())
                        handle._ended(FAILED_TO_START)
                elif kind == "error":
                    self._boot_error = str(event.get("message") or "the unkernel host failed")
                    self._ready.set()
                elif kind == "ready":
                    self.boot_ms = event.get("ms")
                    self._ready.set()
                elif kind == "down":
                    self._down = str(event.get("reason") or "the guest stopped")
                    logger.warning("unkernel: %s", self._down)
        except (OSError, ValueError):
            pass
        finally:
            self._dead = True
            self._ready.set()
            reason = self._down or "the unkernel host exited"
            with self._procs_lock:
                orphans, self._procs = list(self._procs.values()), {}
            for handle in orphans:
                handle._feed(f"\n[{reason}; the next command starts a fresh guest]\n".encode())
                handle._ended(LOST)

    def _read_logs(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stderr is not None
        try:
            for raw in proc.stderr:
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    self._log_tail.append(line)
                    logger.debug("%s", line)
        except (OSError, ValueError):
            pass

    def _tail_note(self) -> str:
        time.sleep(0.05)  # let the log reader catch the host's last words
        lines = [line for line in self._log_tail if "SecurityWarning" not in line]
        return ("\nhost log:\n" + "\n".join(lines[-15:])) if lines else ""
