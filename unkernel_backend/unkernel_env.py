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
import base64
from collections.abc import Mapping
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
#: Where ``tools_dir`` is mounted (always read-only). Its ``bin/`` is linked into ``~/.local/bin``, which
#: is on the guest's default PATH, so the tools are found without an ``export`` (exports do not
#: survive between commands here).
GUEST_TOOLS = "/opt/tools"
PROMPT = "⇒"
READY_TIMEOUT = 120.0
#: An output flood (a binary dump, `seq 1 10000000`) must not grow the host process unbounded.
MAX_BUFFER = 8 * 1024 * 1024
#: The newest bytes are kept separately and always, because the completion marker (and the exit
#: code after it) arrive *last*: capping the retained output must not also swallow the marker, or a
#: finished command looks like a timeout.
TAIL_WINDOW = 64 * 1024
TRUNCATION_NOTE = "\n[output truncated at 8 MiB]"
#: The longest line the guest console takes: measured, lines of 2046 bytes (newline included) go
#: through and 2049 hang the console waiting for the rest. This leaves margin.
MAX_CONSOLE_LINE = 2000
#: Base64 characters per console line when staging data into the guest (see ``_stage_stdin``).
STDIN_CHUNK = 1500

#: Kernel log lines (`[  0.123456] …`) and the launcher's own `[host] …` chatter are not output.

def _result(output: str, code: int) -> dict:
    """A command result. Hermes core reads ``returncode`` (a missing one counts as 0 in the terminal
    tool and as a failure in execute_code's checked setup steps); ``exit_code`` is kept for older
    callers and for this package's own tests."""
    return {"output": output, "returncode": code, "exit_code": code}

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
                 sandbox_dir, tools_dir="", **_ignored):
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
        # os.fspath: a path-like workspace (pathlib.Path, TemporaryDirectory) would otherwise reach
        # the CLI as its repr and the mount would silently not happen.
        self._workspace = os.fspath(workspace) if workspace else ""
        self._sandbox_dir = os.fspath(sandbox_dir) if sandbox_dir else ""
        self._tools_dir = os.fspath(tools_dir) if tools_dir else ""
        # after the mount settings: _guest_path() maps the host workspace onto /work
        self.cwd = self._guest_path(os.fspath(cwd) if cwd else "") or self._home
        self._proc: subprocess.Popen | None = None
        self._buf = ""
        self._tail = ""
        self._truncated = False
        self._lock = threading.Lock()
        # One command at a time on the console. Hermes calls execute() from several threads on one
        # environment (execute_code's kernel polls its cell result and its RPC directory at once);
        # unserialized, one caller's _take() swallowed another's end marker, the victim timed out
        # and the guest restart took every other caller down with it. Re-entrant: execute() holds
        # it across ensure_started, stdin staging and the command itself.
        self._console = threading.RLock()
        atexit.register(self.cleanup)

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
        if self._tools_dir:
            # Read-only regardless of workspace_writable: these are prebuilt payloads (an aarch64
            # Python, static binaries), never a place for the guest to write.
            flags += ["--mount", f"{self._tools_dir}:{GUEST_TOOLS}:ro"]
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
        if not self._wait_for(PROMPT, READY_TIMEOUT):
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
        if self._tools_dir:
            # Same async 9p mount as /work. Wait for its bin/ (the documented layout), then link
            # each entry onto PATH. A tools_dir without bin/ simply adds nothing to PATH.
            bin_dir = shlex.quote(posixpath.join(GUEST_TOOLS, "bin"))
            self._run(
                f"i=0; while [ ! -d {bin_dir} ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done; "
                f"mkdir -p ~/.local/bin && for f in {bin_dir}/*; do "
                '[ -e "$f" ] && ln -sf "$f" ~/.local/bin/; done; true',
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

    def _wait_for(self, token: str, timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if token in self._tail or token in self._buf:
                    return True
            if self._proc is not None and self._proc.poll() is not None:
                time.sleep(0.2)  # let the pump drain what the guest wrote before it exited
                with self._lock:
                    return token in self._tail or token in self._buf
            time.sleep(0.02)
        return False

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

    def execute(self, command: str, cwd: str = "", timeout: int | None = None, *,
                stdin_data: str | bytes | None = None, **kwargs) -> dict:
        """Run *command* in the resident guest and return ``{"output", "returncode", "exit_code"}``.

        ``stdin_data`` becomes the command's stdin. Hermes ships every file this way
        (``base64 -d > path``), execute_code's scripts and RPC replies included.
        """
        with self._console:
            try:
                self.ensure_started()
            except Exception as exc:
                return _result(f"unkernel: {exc}", 125)
            stdin_path = None
            if stdin_data is not None:
                stdin_path, failure = self._stage_stdin(stdin_data, timeout)
                if failure is not None:
                    return failure
            return self._run(command, cwd=cwd, timeout=timeout, stdin_path=stdin_path)

    def _stage_stdin(self, data: str | bytes, timeout: int | None) -> tuple[str | None, dict | None]:
        """Copy *data* to an owner-only guest temp file in short base64 chunks; ``(path, None)``.

        The console is a tty, so a payload cannot be piped in. Each chunk is its own command, so a
        large payload is many ordinary lines rather than one line the tty might cut.
        """
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        encoded = base64.b64encode(raw).decode("ascii")   # [A-Za-z0-9+/=] only: safe in '...'
        stem = f"/tmp/.unk_stdin_{uuid.uuid4().hex[:10]}"
        b64, path = f"{stem}.b64", stem
        steps = [f"umask 077; : > {b64}"]
        steps += [f"printf %s '{encoded[i:i + STDIN_CHUNK]}' >> {b64}"
                  for i in range(0, len(encoded), STDIN_CHUNK)]
        steps.append(f"umask 077; base64 -d {b64} > {path}; __d=$?; rm -f {b64}; exit $__d")
        for step in steps:
            # cwd="" keeps the tracked cwd where it is; every path here is absolute.
            result = self._run(step, timeout=timeout)
            if result["returncode"] != 0:
                self._run(f"rm -f {b64} {path}", timeout=10)
                result["output"] = f"unkernel: staging stdin failed: {result['output']}".rstrip()
                return None, result
        return path, None

    def _run(self, command: str, cwd: str = "", timeout: int | None = None,
             stdin_path: str | None = None) -> dict:
        """Send one command to a guest that is already up (``execute`` after ``ensure_started``)."""
        nonce = uuid.uuid4().hex[:10]
        begin, end = f"__UNKB{nonce}__", f"__UNKE{nonce}__"
        where = self._guest_path(cwd) if cwd else self.cwd
        # Markers are assembled from two quoted pieces so the tty echo of this line cannot contain
        # the strings the reader waits for. The command's stdin is /dev/null (or its staged
        # stdin_data) so an interactive program cannot eat the next command line. It runs through
        # `eval` of one quoted word: pasted raw inside `(...)`, a command starting with `(` became
        # `((`, an arithmetic expression ("division by 0"), and a trailing `#` comment ate the `)`.
        stdin = shlex.quote(stdin_path) if stdin_path else "/dev/null"
        removals = [stdin] if stdin_path else []

        def wrap(body: str) -> str:
            cleanup = f"rm -f {' '.join(removals)}; " if removals else ""
            return (f'echo "__UNK""B{nonce}__"; cd {shlex.quote(where)} 2>/dev/null; '
                    f'({body}) < {stdin} 2>&1; __rc=$?; {cleanup}'
                    f'echo "__UNK""E{nonce}__ $__rc"')

        script = wrap(f"eval {shlex.quote(command)}")
        if len(script.encode("utf-8")) + 1 > MAX_CONSOLE_LINE:
            # Too long for one console line, which would hang waiting for its end: stage the command
            # text like stdin_data and source it in the same subshell.
            staged, failure = self._stage_stdin(command, timeout)
            if failure is not None:
                if stdin_path:
                    self._run(f"rm -f {stdin}", timeout=10)
                return failure
            removals.append(shlex.quote(staged))
            script = wrap(f". {shlex.quote(staged)}")
        self._take()  # drop anything left from the previous command
        try:
            self._proc.stdin.write((script + "\n").encode())
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError, AttributeError) as exc:
            self._kill()
            return _result(f"unkernel: guest process died ({exc}); it will be restarted "
                           "on the next command", 137)

        if not self._wait_for(end, float(timeout or self.timeout)):
            text, tail, truncated = self._take()
            dead = self._proc is None or self._proc.poll() is not None
            self._kill()  # a killed command can leave the tty mid-line: start clean next time
            note = ("\n[the guest exited while the command was running; it will be restarted]"
                    if dead else
                    "\n[command exceeded its timeout; the guest was restarted]")
            return _result(_clean(text + tail) + note + (TRUNCATION_NOTE if truncated else ""),
                           137 if dead else 124)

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
        return _result(output, int(match.group(1)) if match else 0)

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
