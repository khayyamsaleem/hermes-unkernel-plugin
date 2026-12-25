"""The unkernel ``ScriptBackend``: Hermes's shell machinery on top of a guest booted by host.mjs.

Hermes's ``TransportShell`` (what ``ScriptBackend.open`` returns) owns everything a terminal
session needs: the login-environment snapshot, exported variables and the working directory
carried from one command to the next, timeouts, ``/stop``, stdin, background processes and output
capture. This backend only starts a script in the guest and hands back a live handle, the same
contract Hermes's other remote backends meet.
"""

from __future__ import annotations

import fcntl
import functools
import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
import uuid
import weakref
from collections.abc import Callable
from dataclasses import dataclass

from agent.terminal_env_provider import ScriptBackend, ShellScript

from .host import GuestError, GuestHost, GuestProcess, child_env

logger = logging.getLogger(__name__)

HOST_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "host.mjs")
#: Preload that turns fsync into a no-op under the permission model (see the file); only with a data disk.
NOFSYNC_PRELOAD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nofsync.mjs")
GUEST_HOME = "/home/user"
GUEST_WORKSPACE = "/work"
#: Where ``tools_dir`` is mounted (always read-only). Its ``bin/`` is linked into ``~/.local/bin``,
#: which is on the guest's default PATH.
GUEST_TOOLS = "/opt/tools"
GUEST_SCRATCH = "/tmp"
#: unkernel's spawn carries argv and environment in one kwtty OPEN frame of at most 64 KiB. A script
#: longer than this is written to a private file in the guest first (Docker's limit, for comparison,
#: is Linux's 128 KiB per argument).
INLINE_SCRIPT_MAX = 48 * 1024
STAGE_TIMEOUT = 60
#: unkernel's package declares ``engines: node >= 24``.
MIN_NODE = 24
#: Node's permission model covers the network (``--allow-net``) from this major version on.
NET_PERMISSION_NODE = 25


@functools.lru_cache(maxsize=8)
def node_major(node: str) -> int | None:
    """The major version of the ``node`` at *node*, or ``None`` if it does not run."""
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=15,
                             stdin=subprocess.DEVNULL, env=child_env(), check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.match(r"\s*v(\d+)\.", out or "")
    return int(match.group(1)) if match else None


def find_node() -> str | None:
    return shutil.which("node")


def under(path: str, root: str) -> bool:
    """Whether *path* is *root* or inside it (``/home/username`` is not under ``/home/user``)."""
    return path == root or path.startswith(root.rstrip("/") + "/")


def guest_path(path: str, workspace: str) -> str | None:
    """The guest path of a host path in the mounted *workspace*, else None."""
    if not workspace or not path:
        return None
    path, workspace = os.path.normpath(path), os.path.normpath(workspace)
    return GUEST_WORKSPACE + path[len(workspace):] if under(path, workspace) else None


@dataclass
class GuestSpec:
    """Everything one guest boot needs; paths are host paths, already verified to exist."""

    package_dir: str
    distro_image: str
    mem_mb: int
    cpus: int
    network: bool
    tools_dir: str = ""
    workspace: str = ""
    workspace_writable: bool = False
    data_disk: str = ""

    def mounts(self) -> list[dict]:
        # Resolved paths throughout: Node's permission model checks the resolved path, so a mount
        # given through a symlink (macOS /var → /private/var) would be served empty.
        mounts = []
        if self.workspace:
            mounts.append({"host": os.path.realpath(self.workspace), "guest": GUEST_WORKSPACE,
                           "read_only": not self.workspace_writable})
        if self.tools_dir:
            # Read-only whatever workspace_writable says: prebuilt payloads, never guest-writable.
            mounts.append({"host": os.path.realpath(self.tools_dir), "guest": GUEST_TOOLS, "read_only": True})
        return mounts

    def setup_script(self) -> str:
        """Runs once per boot as the guest user, before the first command."""
        steps = []
        if self.tools_dir:
            bin_dir = shlex.quote(f"{GUEST_TOOLS}/bin")
            steps.append(f'mkdir -p ~/.local/bin && for f in {bin_dir}/*; do '
                         '[ -e "$f" ] && ln -sf "$f" ~/.local/bin/; done; true')
        if self.data_disk:
            # The data disk mounts at /data, root's and mode 755: give the guest user a directory.
            steps.append("sudo -n mkdir -p /data/user && sudo -n chown user /data/user")
        steps.append('command -v bash >/dev/null 2>&1 || { echo "this guest image has no bash, which '
                     "Hermes's terminal needs: use the debian image, or put a bash in tools_dir/bin\" >&2; "
                     "exit 1; }")
        return " && ".join(f"{{ {s}; }}" for s in steps)

    def config(self) -> dict:
        return {
            "package_dir": os.path.realpath(self.package_dir),
            "distro_image": os.path.realpath(self.distro_image),
            "mem_mb": self.mem_mb,
            "cpus": self.cpus,
            "network": self.network,
            "mounts": self.mounts(),
            "data_disk": os.path.join(os.path.realpath(os.path.dirname(self.data_disk)),
                                      os.path.basename(self.data_disk)) if self.data_disk else None,
            "setup": self.setup_script(),
        }


def node_argv(node: str, spec: GuestSpec, *, permissions: bool, major: int | None) -> list[str]:
    """``node [permission flags] host.mjs``. Under the permission model the host may read only the
    package, the image, its mounts and its own script, write only a writable workspace and its own
    data disk, start no child processes, load no addons and (network off, Node 25+) open no
    sockets. Worker threads inherit all of it."""
    argv = [node]
    if major is not None and major >= 22:
        argv.append("--disable-warning=SecurityWarning")  # the --allow-worker notice, every boot
    if permissions:
        reads = [HOST_SCRIPT, spec.package_dir, spec.distro_image]
        writes = []
        if spec.workspace:
            reads.append(spec.workspace)
            if spec.workspace_writable:
                writes.append(spec.workspace)
        if spec.tools_dir:
            reads.append(spec.tools_dir)
        for path in (*reads, spec.data_disk):
            if "*" in path:  # a wildcard to Node: it would grant everything that shares the prefix
                raise ValueError(f"unkernel cannot confine its host to a path containing '*': {path}")
        if spec.data_disk:
            # This disk and the SDK's temporary name for it (`<disk>.tmp-<pid>`), not the directory:
            # other sessions' disks live there too.
            reads += [f"{spec.data_disk}*", NOFSYNC_PRELOAD]
            writes.append(f"{spec.data_disk}*")
            argv.append(f"--import={NOFSYNC_PRELOAD}")
        argv += ["--permission", "--allow-worker"]
        argv += [f"--allow-fs-read={os.path.realpath(p)}" for p in dict.fromkeys(reads)]
        argv += [f"--allow-fs-write={os.path.realpath(p)}" for p in dict.fromkeys(writes)]
        if spec.network and major is not None and major >= NET_PERMISSION_NODE:
            argv.append("--allow-net")
    argv.append(HOST_SCRIPT)
    return argv


class UnkernelBackend(ScriptBackend):
    """Runs Hermes's bash scripts in one resident guest, rebooting it if it dies."""

    def __init__(self, make_host: Callable[[], GuestHost], *, data_disk: str = "", workspace: str = "") -> None:
        self._make_host = make_host
        self._data_disk = data_disk
        self._disk_lock: int | None = None
        self._workspace = workspace
        self._host: GuestHost | None = None
        self._lock = threading.Lock()
        self._env_ref: Callable[[], object] | None = None
        self._boots = 0
        self._closed = False

    def prepare(self, command: str, cwd: str) -> str:
        """Start in the guest path of a host working directory. Hermes passes the session's host
        directory as each command's cwd when it does not look like a host path to it (/srv/project,
        a macOS temporary directory); the guest cannot ``cd`` there and would start in ``/``."""
        path = guest_path(cwd, self._workspace)
        return f"cd -- {shlex.quote(path)} || exit 1\n{command}" if path else command

    def attach(self, env: object) -> None:
        """Remember the environment ``open()`` returned, to tell it when the guest was replaced."""
        self._env_ref = weakref.ref(env)

    def boot(self) -> GuestHost:
        """The running guest, booting (or rebooting) it first if needed."""
        with self._lock:
            if self._closed:
                raise GuestError("this unkernel environment was cleaned up")
            host = self._host
            if host is not None and host.alive():
                return host
            if host is not None:
                host.close(force=True)
                self._host = None
                self._sync_disk()
            self._lock_disk()
            host = self._make_host()
            host.start()
            self._host = host
            if self._data_disk:
                os.chmod(self._data_disk, 0o600)
            self._boots += 1
            logger.info("unkernel: guest up in %s ms (boot %s)", host.boot_ms, self._boots)
            if self._boots > 1:
                # Files in the guest and its background jobs are gone: Hermes says so to the model.
                env = self._env_ref() if self._env_ref else None
                mark = getattr(env, "_mark_recreated", None)
                if callable(mark):
                    mark()
            return host

    def start(self, request: ShellScript) -> GuestProcess:
        host = self.boot()
        bash = ["bash", "-l"] if request.login else ["bash"]
        if len(request.script.encode("utf-8")) <= INLINE_SCRIPT_MAX:
            return host.spawn([*bash, "-c", request.script], request.stdin)
        path = self._stage(host, request.script)
        if path is None:
            return host.spawn(["sh", "-c", 'echo "unkernel: could not write a long command to the guest\'s /tmp" >&2; '
                                           "exit 125"])
        return host.spawn([*bash, path], request.stdin)

    @staticmethod
    def _stage(host: GuestHost, script: str) -> str | None:
        """Write *script* to a private file in the guest; its first line removes it once bash has it open."""
        path = f"{GUEST_SCRATCH}/.hermes-script-{uuid.uuid4().hex}"
        writer = host.spawn(["sh", "-c", 'umask 077 && cat > "$1"', "sh", path], 'rm -f -- "$0"\n' + script)
        try:
            output = writer.stdout.read()
            code = writer.wait(timeout=STAGE_TIMEOUT)
        except subprocess.TimeoutExpired:
            writer.kill()
            return None
        finally:
            writer.stdout.close()
        if code != 0:
            logger.warning("unkernel: staging a long command failed (%s): %s", code, output[-300:])
            return None
        return path

    def close(self) -> None:
        with self._lock:
            self._closed = True
            host, self._host = self._host, None
        if host is not None:
            host.close()
        self._sync_disk()
        if self._disk_lock is not None:
            os.close(self._disk_lock)
            self._disk_lock = None

    def _lock_disk(self) -> None:
        """Hold the data disk for this guest: two kernels writing one ext4 image would corrupt it."""
        if not self._data_disk or self._disk_lock is not None:
            return
        fd = os.open(f"{self._data_disk}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise GuestError(f"the data disk {self._data_disk} is in use by another session") from exc
        self._disk_lock = fd

    def _sync_disk(self) -> None:
        """fsync the data disk image once its guest is down: confined, Node cannot (nofsync.mjs)."""
        if not self._data_disk:
            return
        try:
            fd = os.open(self._data_disk, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError as exc:
            logger.warning("unkernel: could not fsync %s: %s", self._data_disk, exc)
        finally:
            os.close(fd)
