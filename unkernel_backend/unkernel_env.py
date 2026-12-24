"""The unkernel guest environment: one long-lived guest process per Hermes environment.

One ``unkernel`` process is started per environment and kept alive, so a command costs a write to
its stdin and a read of its stdout instead of a fresh boot (booting per command costs ~4.4 s; a
resident guest answers a trivial command in 30-100 ms).

Three things about driving unkernel's console are not obvious and are handled here:

* **Never read it with ``readline()``.** The shell prompt (``~ ⇒ ``) carries no trailing newline, so
  a line-based reader parks it in its own buffer and the caller waits for a prompt that was already
  printed. :meth:`UnkernelEnvironment._pump` reads bytes with ``os.read`` into a bounded string.
* **Never put the completion marker on the command's own line.** The console echoes an input line
  when the shell reads it, so ``cmd; echo MARKER`` matches that echo immediately and every result
  and timing becomes a lie. The command goes on one line, ``echo MARKER $?`` on the next.
* **Give the command ``/dev/null`` for stdin.** Otherwise an interactive program (``read``, a pager,
  ``cp -i``) eats the next command line, and the environment desynchronises.
"""

from __future__ import annotations

import atexit
from collections.abc import Callable, Mapping
import logging
import os
import posixpath
import re
import shlex
import subprocess
import threading
import time
import uuid

logger = logging.getLogger(__name__)

DEFAULT_GUEST_HOME = "/home/user"
GUEST_WORKSPACE = "/work"
PROMPT = "⇒"
READY_TIMEOUT = 120.0
#: An output flood (a binary dump, `seq 1 10000000`) must not grow the host process unbounded.
MAX_BUFFER = 8 * 1024 * 1024
#: The newest bytes are kept separately and always, because the completion marker (and the exit
#: code after it) arrive *last*: capping the retained output must not also swallow the marker, or a
#: finished command looks like a timeout.
TAIL_WINDOW = 64 * 1024
TRUNCATION_NOTE = "\n[output truncated at 8 MiB]"

#: Kernel log lines (`[  0.123456] …`) and the launcher's own `[host] …` chatter are not output.
_NOISE = re.compile(r"^(\[\s*\d+\.\d+\]|\[host\])\s")

#: Explicit allowlist for the Node/npx child process so Hermes's API keys and auth tokens never
#: enter the subprocess environment.
_CHILD_ENV_ALLOWLIST = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "UNKERNEL_CACHE_DIR",
    # Proxy / TLS settings needed when npx fetches unkernel or unkernel fetches a guest image.
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    # npm cache / registry / proxy settings (never auth tokens).
    "NPM_CONFIG_CACHE",
    "npm_config_cache",
    "NPM_CONFIG_REGISTRY",
    "npm_config_registry",
    "NPM_CONFIG_PROXY",
    "npm_config_proxy",
    "NPM_CONFIG_HTTPS_PROXY",
    "npm_config_https_proxy",
    "NPM_CONFIG_CAFILE",
    "npm_config_cafile",
    "NPM_CONFIG_OFFLINE",
    "npm_config_offline",
    "NPM_CONFIG_PREFER_OFFLINE",
    "npm_config_prefer_offline",
})


def child_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Minimal environment for the Node/npx child: PATH, HOME, locale, and npm cache/proxy vars."""
    env = os.environ if source is None else source
    return {k: v for k, v in env.items() if k in _CHILD_ENV_ALLOWLIST}


def _safe_disk_id(task_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", str(task_id or "default")).strip(".")
    return cleaned or "default"


def parse_port_forwards(raw: object) -> list[tuple[int, int]]:
    """Parse ``HOSTPORT:GUESTPORT`` entries (list or comma/newline string), validating 1..65535."""
    if not raw:
        return []
    items = (
        [str(x).strip() for x in raw if str(x).strip()]
        if isinstance(raw, (list, tuple))
        else [p.strip() for p in re.split(r"[\n,]+", str(raw)) if p.strip()]
    )
    out: list[tuple[int, int]] = []
    for item in items:
        m = re.match(r"^(\d+):(\d+)$", item)
        if not m:
            raise ValueError(f"invalid port_forwards entry {item!r}; expected HOSTPORT:GUESTPORT")
        host_p, guest_p = int(m.group(1)), int(m.group(2))
        if not (1 <= host_p <= 65535 and 1 <= guest_p <= 65535):
            raise ValueError(f"port out of range (1..65535) in port_forwards entry {item!r}")
        out.append((host_p, guest_p))
    return out


def _clean(text: str) -> str:
    """Drop boot/launcher noise and terminal padding; keep the command's own output verbatim."""
    out = []
    for raw in text.replace("\r", "").split("\n"):
        line = raw.rstrip()
        if not line or _NOISE.match(line):
            continue
        if line.strip() in ("~ ⇒", "⇒") or line.startswith("Welcome to "):
            continue
        out.append(line)
    return "\n".join(out)


class UnkernelEnvironment:
    """Duck-typed Hermes environment: ``execute()`` + ``cleanup()`` are the whole contract.

    ``uses_host_filesystem`` stays False so the file tools go through :meth:`execute` and see
    exactly what the guest sees — never the host.
    """

    uses_host_filesystem = False
    cleanup_stops_processes = True

    def __init__(self, *, argv, cwd, timeout, task_id, distro, mem_mb, cpus, network,
                 mount_workspace, workspace_writable, persistent_disk, workspace,
                 sandbox_dir, persist_env: bool = True, port_forwards: object = "",
                 interrupt_check: Callable[[], bool] | None = None,
                 activity_callback: Callable[[str], None] | None = None,
                 activity_interval: float = 10.0, **_ignored):
        self._argv = list(argv)
        self._home = DEFAULT_GUEST_HOME
        self.timeout = int(timeout or 120)
        self.task_id = task_id
        self._distro = distro
        self._mem_mb = int(mem_mb)
        self._cpus = int(cpus)
        self._network = bool(network)
        self._mount = bool(mount_workspace)
        self._writable = bool(workspace_writable)
        self._persistent = bool(persistent_disk)
        self._persist_env = bool(persist_env)
        self._port_forwards = parse_port_forwards(port_forwards)
        self._interrupt_check = interrupt_check
        self._activity_callback = activity_callback
        self._activity_interval = float(activity_interval or 10.0)
        self._cancel_event = threading.Event()
        self._env_file = f"/tmp/.unkernel_env_{uuid.uuid4().hex[:10]}"
        # os.fspath: a path-like workspace (pathlib.Path, TemporaryDirectory) would otherwise reach
        # the CLI as its repr and the mount would silently not happen.
        self._workspace = os.fspath(workspace) if workspace else ""
        self._sandbox_dir = os.fspath(sandbox_dir) if sandbox_dir else ""
        # after the mount settings: _guest_path() maps the host workspace onto /work
        self.cwd = self._guest_path(os.fspath(cwd) if cwd else "") or self._home
        self._proc: subprocess.Popen | None = None
        self._buf = ""
        self._tail = ""
        self._truncated = False
        self._lock = threading.Lock()
        atexit.register(self.cleanup)

    def cancel(self) -> None:
        """Signal any in-flight command to abort cleanly (returns exit_code 130)."""
        self._cancel_event.set()

    # ---- helpers ---------------------------------------------------------

    def _guest_path(self, path: str) -> str:
        """Map a Hermes cwd onto the guest: the mount point covers the host workspace."""
        if not path or path == "~":
            return ""
        if posixpath.isabs(path):
            if self._mount and self._workspace and path.startswith(self._workspace):
                rest = path[len(self._workspace):].lstrip("/")
                return posixpath.join(GUEST_WORKSPACE, rest) if rest else GUEST_WORKSPACE
            return path
        return posixpath.join(self._home, path)

    def _flags(self) -> list[str]:
        flags = ["--distro", self._distro, "--mem", str(self._mem_mb), "--cpus", str(self._cpus)]
        if not self._network:
            flags.append("--no-net")  # also cuts the guest's route to the host's loopback
        if self._mount:
            mode = "" if self._writable else ":ro"
            flags += ["--mount", f"{self._workspace}:{GUEST_WORKSPACE}{mode}"]
        for host_port, guest_port in self._port_forwards:
            flags += ["--forward", f"{host_port}:{guest_port}"]
        if self._persistent:
            if not self._sandbox_dir:
                raise ValueError("persistent_disk=True requires a non-empty sandbox_dir")
            os.makedirs(self._sandbox_dir, exist_ok=True)
            flags += ["--data", os.path.join(self._sandbox_dir, f"{_safe_disk_id(self.task_id)}.img")]
        return flags

    # ---- lifecycle -------------------------------------------------------

    def ensure_started(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        logger.info("unkernel: booting guest (%s, %s MiB, %s CPUs, network=%s, mount=%s%s)",
                    self._distro, self._mem_mb, self._cpus, self._network,
                    GUEST_WORKSPACE if self._mount else "none", "" if self._writable else " ro")
        self._proc = subprocess.Popen(
            [*self._argv, *self._flags()],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=child_env(),
            bufsize=0,  # binary pipes; the console is read with os.read (see _pump)
        )
        self._buf, self._tail, self._truncated = "", "", False
        threading.Thread(target=self._pump, daemon=True).start()
        if self._wait_for(PROMPT, READY_TIMEOUT) != "matched":
            boot = _clean(self._buf)[-600:]
            self._kill()
            raise RuntimeError(
                "unkernel guest did not reach a shell prompt within "
                f"{READY_TIMEOUT:.0f}s (distro image download or boot failure). Last output:\n{boot}"
            )
        if self._mount:
            # unkernel mounts 9p host shares asynchronously around when the shell prompt appears.
            self._run(
                f"i=0; while [ ! -d {shlex.quote(GUEST_WORKSPACE)} ] && [ $i -lt 50 ]; "
                "do sleep 0.1; i=$((i+1)); done",
                timeout=10,
            )
        if self._persistent:
            # The --data disk is mounted at /data mode 755 owned by root, so the guest user cannot
            # write it (verified upstream: `touch /data/x` → Permission denied). Make the guest its
            # own durable directory once per boot, through the passwordless sudo the images carry.
            self._run("sudo -n mkdir -p /data/user && sudo -n chown user /data/user", timeout=30)

    def _pump(self) -> None:
        proc = self._proc
        fd = proc.stdout.fileno()
        while True:
            try:
                chunk = os.read(fd, 65536)
            except (OSError, ValueError):
                return
            if not chunk:
                return
            text = chunk.decode("utf-8", "replace")
            with self._lock:
                self._tail = (self._tail + text)[-TAIL_WINDOW:]
                if len(self._buf) < MAX_BUFFER:
                    self._buf += text
                else:
                    self._truncated = True

    def _wait_for(self, token: str, timeout: float, *,
                  interrupt_check: Callable[[], bool] | None = None,
                  activity_callback: Callable[[str], None] | None = None) -> str:
        """Wait for *token* in output; returns ``"matched"``, ``"interrupted"``, or ``"timeout"``."""
        start = time.monotonic()
        deadline = start + timeout
        last_activity = start
        check_fn = interrupt_check if interrupt_check is not None else self._interrupt_check
        act_fn = activity_callback if activity_callback is not None else self._activity_callback
        while time.monotonic() < deadline:
            if self._cancel_event.is_set():
                return "interrupted"
            if check_fn is not None:
                try:
                    if check_fn():
                        return "interrupted"
                except Exception:
                    pass
            with self._lock:
                if token in self._tail or token in self._buf:
                    return "matched"
            if self._proc is not None and self._proc.poll() is not None:
                time.sleep(0.2)  # let the pump drain what the guest wrote before it exited
                with self._lock:
                    return "matched" if (token in self._tail or token in self._buf) else "timeout"
            if act_fn is not None and (time.monotonic() - last_activity) >= self._activity_interval:
                last_activity = time.monotonic()
                try:
                    act_fn(f"unkernel command running ({int(last_activity - start)}s elapsed)")
                except Exception:
                    pass
            time.sleep(0.02)
        return "timeout"

    def _take(self) -> tuple[str, str, bool]:
        with self._lock:
            text, tail, truncated = self._buf, self._tail, self._truncated
            self._buf, self._tail, self._truncated = "", "", False
        return text, tail, truncated

    def _kill(self) -> None:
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
            try:
                proc.stdin.close()
            except Exception:
                pass

    # ---- the contract ----------------------------------------------------

    def execute(self, command: str, cwd: str = "", timeout: int | None = None, **kwargs) -> dict:
        """Run *command* in the resident guest and return ``{"output", "exit_code"}``."""
        self._cancel_event.clear()
        try:
            self.ensure_started()
        except Exception as exc:
            return {"output": f"unkernel: {exc}", "exit_code": 125}
        return self._run(
            command,
            cwd=cwd,
            timeout=timeout,
            persist_env=self._persist_env,
            interrupt_check=kwargs.get("interrupt_check"),
            activity_callback=kwargs.get("activity_callback"),
        )

    def _run(self, command: str, cwd: str = "", timeout: int | None = None, *,
             persist_env: bool = False,
             interrupt_check: Callable[[], bool] | None = None,
             activity_callback: Callable[[str], None] | None = None) -> dict:
        """Send one command to a guest that is already up (``execute`` after ``ensure_started``)."""
        nonce = uuid.uuid4().hex[:10]
        begin, end = f"__UNKB{nonce}__", f"__UNKE{nonce}__"
        where = self._guest_path(cwd) if cwd else self.cwd
        if persist_env:
            ef = shlex.quote(self._env_file)
            et = shlex.quote(f"{self._env_file}.tmp")
            cmd_body = command.rstrip().rstrip(";")
            inner = (
                f"[ -f {ef} ] && . {ef} 2>/dev/null; "
                f"{{ {cmd_body}; }}; __urc=$?; "
                f"( set +e; unset PWD OLDPWD SHLVL _ OPTIND IFS PS1 PS2 PS4 2>/dev/null; "
                f"export -p > {et} 2>/dev/null && mv -f {et} {ef} ) 2>/dev/null; "
                f"exit $__urc"
            )
        else:
            inner = command
        # Markers are assembled from two quoted pieces so the tty echo of this line cannot contain
        # the strings the reader waits for; the command's own stdin comes from /dev/null so an
        # interactive program cannot eat the next command line.
        script = (f'echo "__UNK""B{nonce}__"; cd {shlex.quote(where)} 2>/dev/null; '
                  f'({inner}) < /dev/null 2>&1; __rc=$?; echo "__UNK""E{nonce}__ $__rc"')
        self._take()  # drop anything left from the previous command
        try:
            self._proc.stdin.write((script + "\n").encode())
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError, AttributeError) as exc:
            self._kill()
            return {"output": f"unkernel: guest process died ({exc}); it will be restarted "
                              "on the next command", "exit_code": 137}

        try:
            status = self._wait_for(
                end,
                float(timeout or self.timeout),
                interrupt_check=interrupt_check,
                activity_callback=activity_callback,
            )
        except KeyboardInterrupt:
            status = "interrupted"

        if status != "matched":
            text, tail, truncated = self._take()
            dead = self._proc is None or self._proc.poll() is not None
            self._kill()  # an interrupted or timed-out command can leave the tty mid-line: start clean
            self._cancel_event.clear()
            if status == "interrupted":
                note = "\n[command interrupted; the guest was restarted]"
                rc = 130
            elif dead:
                note = "\n[the guest exited while the command was running; it will be restarted]"
                rc = 137
            else:
                note = "\n[command exceeded its timeout; the guest was restarted]"
                rc = 124
            return {"output": _clean(text + tail) + note + (TRUNCATION_NOTE if truncated else ""),
                    "exit_code": rc}

        text, tail, truncated = self._take()
        body = text.split(begin, 1)[-1]
        head, sep, rest = body.partition(end)
        if not sep:
            # A flood pushed the marker past the retained window; it is always in the tail window.
            at = tail.find(end)
            head = head + tail[:at] if at >= 0 else head
            rest = tail[at + len(end):] if at >= 0 else ""
        match = re.match(r"\s*(\d+)", rest)
        code = int(match.group(1)) if match else 0
        if cwd:
            self.cwd = where
        elif code == 0:
            # Track a leading `cd` the way the built-in backends do: Hermes' file tools and later
            # commands start from the directory the previous command left the shell in.
            moved = re.match(r"\s*cd\s+(?P<path>[^\s;&|]+)\s*(?:&&|;|\|\||$)", command)
            if moved:
                target = moved.group("path").strip("'\"")
                if target.startswith("/"):
                    self.cwd = posixpath.normpath(target)
                elif target and target != "-":
                    self.cwd = posixpath.normpath(posixpath.join(self.cwd, target))
        output = _clean(head)
        if truncated:
            output += TRUNCATION_NOTE
        return {"output": output, "exit_code": int(match.group(1)) if match else 0}

    def get_temp_dir(self) -> str:
        return "/tmp"

    def cleanup(self) -> None:
        """Power the guest off; a raise here would skip settling this environment's processes."""
        proc, self._proc = self._proc, None
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.stdin.write(b"poweroff\n")
            proc.stdin.flush()
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
