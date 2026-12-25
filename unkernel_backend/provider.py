"""The ``unkernel`` terminal backend provider: classification, health checks, environment creation."""

from __future__ import annotations

import hashlib
import logging
import os
import re
from typing import Any, Callable, Optional

from agent.terminal_env_provider import TerminalEnvironmentProvider

from . import assets
from .backend import (GUEST_HOME, GUEST_SCRATCH, GUEST_WORKSPACE, MIN_NODE, NET_PERMISSION_NODE,
                      GuestSpec, UnkernelBackend, find_node, guest_path, node_argv, node_major, under)
from .host import GuestError, GuestHost

logger = logging.getLogger(__name__)

BACKEND_NAME = "unkernel"
INSTALL_URL = "https://unkernel.dev"
#: unkernel publishes date-stamped prereleases. Its package integrity and guest image hashes are
#: recorded in assets.PINS; bump both together, deliberately.
DEFAULT_VERSION = next(iter(assets.PINS))

#: Settings a user may set (plugin-scoped via `hermes plugins config unkernel`, `terminal.unkernel_*`
#: in config.yaml, or `UNKERNEL_*` in the environment). Declared in plugin.yaml's config_schema.
_SETTINGS = {
    "distro": "debian",
    "version": DEFAULT_VERSION,
    "mem_mb": 1024,
    "cpus": 1,
    "network": False,
    "mount_workspace": False,
    "workspace_writable": False,
    "persistent_disk": False,
    "sandbox_dir": "",
    "tools_dir": "",
    "assets_dir": "",
    "cache_dir": "",
    "node_permissions": True,
}

#: unkernel's kernel is wasm32: its memory is one WebAssembly.Memory, at most 4 GiB. Asking for more
#: fails the boot ("more than 4 GiB needs the wasm64 (memory64) kernel"), so requests are capped here.
MAX_MEM_MB = 4096
MAX_CPUS = 8

_CONTAINER_KEYS = ("container_memory", "container_cpu", "container_persistent")
#: Guest directories a session may start in; a host directory of the same name is not a workspace.
_GUEST_ROOTS = (GUEST_HOME, GUEST_WORKSPACE, "/tmp", "/opt/tools", "/data")


def _connection_error(reason: str, hint: str = "") -> Exception:
    """Hermes's EnvironmentConnectionError: the agent gets the reason and the hint as a degraded
    result and the next command tries to create the environment again."""
    try:
        from hermes_sdk.terminal import EnvironmentConnectionError  # public since Hermes 1.1.0
        return EnvironmentConnectionError(reason, retry_hint=hint)
    except Exception:
        return RuntimeError(f"{reason} {hint}".strip())


def hermes_container_defaults() -> dict[str, Any]:
    """Hermes's own ``terminal.container_*`` defaults, sized for Docker (5120 MiB, persistent).

    Core hands these to every backend in ``container_config`` whether or not anyone set them, so a
    value equal to its default says nothing about what the caller wants.
    """
    try:
        from hermes_cli.config import DEFAULT_CONFIG
        terminal = DEFAULT_CONFIG.get("terminal") or {}
        return {key: terminal[key] for key in _CONTAINER_KEYS if key in terminal}
    except Exception:
        return {}


def _hermes_home() -> str:
    try:
        import hermes_constants
        return str(hermes_constants.get_hermes_home())
    except Exception:
        home = os.environ.get("HERMES_HOME", "").strip()
        return os.path.expanduser(home) if home else os.path.expanduser("~/.hermes")


def default_sandbox_dir() -> str:
    """Resolve the default persistent-disk directory per call from the active Hermes profile."""
    return os.path.join(_hermes_home(), "sandboxes", "unkernel")


def default_cache_dir() -> str:
    """Where the verified package and guest images are kept once downloaded."""
    return os.path.join(_hermes_home(), "cache", "unkernel")


def _disk_id(task_id: str) -> str:
    """A file name for *task_id*'s disk. Ids that had to be changed get a hash of the original, so
    no two tasks (``a:b`` and ``a_b``) ever share a disk."""
    name = re.sub(r"[^A-Za-z0-9._-]", "_", task_id).strip(".")[:80]
    if name != task_id:
        name += "-" + hashlib.sha256(task_id.encode()).hexdigest()[:12]
    return name


def _holds_credentials(path: str) -> bool:
    """Whether *path* contains the user's home (``~/.ssh``, ``~/.aws``) or touches a Hermes home (its
    ``.env``): too much to hand a sandbox, even read-only. ``/`` contains both."""
    path = os.path.realpath(path)
    hermes = {os.path.realpath(p) for p in (_hermes_home(), os.path.expanduser("~/.hermes"))}
    return (under(os.path.realpath(os.path.expanduser("~")), path)
            or any(under(home, path) or under(path, home) for home in hermes))


def _guest_cwd(cwd: str, workspace: str) -> str:
    """The guest directory the session starts in."""
    mapped = guest_path(cwd, workspace)
    if mapped:
        return mapped
    if workspace and cwd in ("", "~", GUEST_HOME):  # Hermes's default for this backend, not a choice
        return GUEST_WORKSPACE
    if cwd in _GUEST_ROOTS or (any(under(cwd, root) for root in _GUEST_ROOTS) and not os.path.isdir(cwd)):
        return cwd
    return GUEST_HOME  # including a host directory under /tmp that is not mounted


class UnkernelProvider(TerminalEnvironmentProvider):
    """A daemonless local sandbox: an aarch64 Linux guest inside a WebAssembly kernel."""

    name = BACKEND_NAME
    display_name = "unkernel"
    # Commands run in the guest, not on this host, and it has its own filesystem rooted away from
    # ours: container-style path/cwd handling and host-hint suppression are both correct.
    is_remote = True
    is_container = True
    supports_streams = False
    session_isolated_when_nonpersistent = True

    def __init__(self, get_config: Optional[Callable[..., Any]] = None,
                 session_cwd: Optional[Callable[[], str]] = None) -> None:
        self._get_config = get_config
        self._session_cwd = session_cwd

    # ---- settings --------------------------------------------------------

    def _cfg(self, key: str, default: Any = None) -> Any:
        """Resolve a setting: plugin config → ``terminal.unkernel_<key>`` → ``UNKERNEL_<KEY>`` → default."""
        if self._get_config is not None:
            try:
                value = self._get_config(key, None)
            except TypeError:
                value = self._get_config(key)
            except Exception:  # a broken config store must not take the backend down
                value = None
            if value is not None:
                return value
        terminal = self._terminal_config()
        value = terminal.get(f"unkernel_{key}")
        if value is not None:
            return value
        env = os.getenv(f"UNKERNEL_{key.upper()}")
        if env is not None:
            return env
        return _SETTINGS.get(key, default)

    @staticmethod
    def _terminal_config() -> dict:
        try:
            from hermes_cli.config import load_config_readonly
            terminal = load_config_readonly().get("terminal")
            return terminal if isinstance(terminal, dict) else {}
        except Exception:
            return {}

    def _bool(self, key: str) -> bool:
        value = self._cfg(key, _SETTINGS.get(key))
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    def _int(self, key: str) -> int:
        try:
            return int(self._cfg(key, _SETTINGS.get(key)))
        except (TypeError, ValueError):
            return int(_SETTINGS[key])

    def _str(self, key: str) -> str:
        return str(self._cfg(key, _SETTINGS.get(key)) or "").strip()

    def _version(self) -> str:
        return self._str("version") or DEFAULT_VERSION

    def _cache_dir(self) -> str:
        configured = self._str("cache_dir")
        return os.path.expanduser(configured) if configured else default_cache_dir()

    def _assets_dir(self) -> str:
        configured = self._str("assets_dir")
        return os.path.expanduser(configured) if configured else ""

    # ---- presentation ----------------------------------------------------

    @property
    def description(self) -> str:
        return "Run commands in a WebAssembly-booted aarch64 Linux guest (no Docker, no VM, no cloud)."

    @property
    def env_description(self) -> str:
        # Reaches the system prompt, so the model knows it has an arm64 Linux box, not this host,
        # and what to do instead of fighting the guest when the work does not fit it.
        return ("an unkernel guest: Linux (aarch64) inside a WebAssembly kernel, no host filesystem "
                "access, x86_64 binaries will not run. If a task needs x86_64, systemd, a CPU-heavy "
                "build or the network, say so and let the user switch terminal.backend "
                "(docker, modal, daytona, vercel_sandbox, ssh) rather than working around it.")

    @property
    def default_cwd(self) -> str:
        return GUEST_HOME

    @property
    def skip_container_guards(self) -> bool:
        """Disposable only while it can change nothing outside itself: a writable mount reaches host
        files and the network reaches other machines, so either keeps command approvals on."""
        writable_mount = self._bool("mount_workspace") and self._bool("workspace_writable")
        return not (writable_mount or self._bool("network"))

    # ---- health ----------------------------------------------------------

    def _node_status(self) -> tuple[Optional[str], Optional[int]]:
        node = find_node()
        return node, (node_major(node) if node else None)

    def is_available(self) -> bool:
        """Cheap and offline: is there a ``node`` on PATH? (Its version is checked on creation.)"""
        return find_node() is not None

    def check_requirements(self, config: dict[str, Any]) -> bool:
        node, major = self._node_status()
        if node is None:
            logger.error("unkernel backend selected but `node` is not on PATH. Install Node %s+: %s",
                         MIN_NODE, INSTALL_URL)
            return False
        if major is None or major < MIN_NODE:
            logger.error("unkernel backend selected but %s is Node %s; unkernel needs Node %s+",
                         node, major, MIN_NODE)
            return False
        try:
            assets.pins_for(self._version())
        except assets.AssetError as exc:
            logger.error("unkernel: %s", exc)
            return False
        return True

    def probe(self) -> tuple[str, str]:
        node, major = self._node_status()
        if node is None:
            return ("needs_setup", f"Node {MIN_NODE}+ is not on PATH.")
        if major is None or major < MIN_NODE:
            return ("unavailable", f"{node} is Node {major}; unkernel needs {MIN_NODE}+.")
        return ("ready", "")

    def setup_instructions(self) -> list[str]:
        node, major = self._node_status()
        lines = [f"Runtime: {node} (Node {major})" if node and major
                 else f"Install Node {MIN_NODE}+. {INSTALL_URL}"]
        lines.append(f"unkernel {self._version()} and the {self._str('distro') or 'debian'} image are "
                     "downloaded once, checked against hashes recorded in the plugin, and kept in "
                     f"{self._assets_dir() or self._cache_dir()}.")
        lines.append("Guest network is OFF by default; `hermes plugins config unkernel` (or "
                     "`terminal.unkernel_network: true`) when commands need apt/apk installs.")
        lines.append("The guest is aarch64-only and has no systemd. For x86_64 payloads, systemd "
                     "services, CPU-heavy builds or container images, use another backend: "
                     "`hermes config set terminal.backend docker` (or modal / daytona / "
                     "vercel_sandbox / ssh), and keep this one for throwaway Linux work.")
        return lines

    def post_setup(self) -> None:
        """Fetch and verify the package and image once, so the first real command does not wait."""
        try:
            self._resolve_assets(self._str("distro") or "debian")
        except Exception as exc:  # never fail setup because a mirror is slow
            logger.warning("unkernel: pre-fetch skipped (%s)", exc)

    def doctor_checks(self) -> list[tuple[bool, str, str]]:
        node, major = self._node_status()
        version, distro = self._version(), self._str("distro") or "debian"
        confined, net = self._bool("node_permissions"), self._bool("network")
        try:
            files = (True, ", ".join(self._resolve_assets(distro, fetch=False)))
        except assets.AssetError as exc:
            files = (False, f"{exc}; downloaded on first use")
        confinement = "off (node_permissions: false)"
        if confined:
            confinement = "Node permission model: reads limited to the package, image and mounts"
            if not net:
                confinement += ("; no sockets" if (major or 0) >= NET_PERMISSION_NODE
                                else f"; sockets not covered before Node {NET_PERMISSION_NODE}")
        mount = ("not mounted" if not self._bool("mount_workspace")
                 else "writable" if self._bool("workspace_writable") else "read-only")
        return [
            (bool(node) and (major or 0) >= MIN_NODE, "unkernel runtime",
             f"{node} (Node {major})" if node else f"node not found: install Node {MIN_NODE}+"),
            (version in assets.PINS, "unkernel version",
             f"{version} ({'hashes recorded in the plugin' if version in assets.PINS else 'no recorded hashes'})"),
            (files[0], "unkernel files (verified)", files[1]),
            (confined, "unkernel host confinement", confinement),
            (True, "unkernel isolation", f"network {'on' if net else 'off'}, workspace {mount}"),
        ]

    # ---- creation --------------------------------------------------------

    def _resolve_assets(self, distro: str, *, fetch: bool = True) -> tuple[str, str]:
        """``(package_dir, image)``: verified copies, downloaded into the cache when missing."""
        version = self._version()
        kwargs = dict(cache_dir=self._cache_dir(), assets_dir=self._assets_dir(), fetch=fetch)
        package = assets.package_dir(version, **kwargs)
        if os.path.isabs(distro):
            return package, distro
        return package, assets.distro_image(version, distro, **kwargs)

    def _distro(self, image: Optional[str]) -> str:
        """The configured distro, or a batch run's per-task image: a known distro name or an
        absolute path to a local image file. URLs and anything else are refused."""
        choice = (image or "").strip() or (self._str("distro") or "debian")
        if os.path.isabs(choice):
            if not os.path.isfile(choice):
                raise ValueError(f"unkernel image {choice!r} is not a file")
            return choice
        known = assets.pins_for(self._version())["distros"]
        if choice not in known:
            raise ValueError(f"unkernel distro {choice!r} is not one of {', '.join(known)} "
                             "(or an absolute path to an image file)")
        return choice

    def _workspace(self, cwd: str) -> str:
        """The host directory to mount at /work, or "". Off unless asked for, as Docker's is in Hermes.

        It is the directory Hermes starts the session in or, when Hermes replaced that with this
        backend's default (it does for anything under /Users or /home), the session's own record."""
        if not self._bool("mount_workspace"):
            return ""
        for path in (cwd, self._session_cwd() if self._session_cwd else ""):
            if path and path not in _GUEST_ROOTS and os.path.isabs(path) and os.path.isdir(path):
                if not _holds_credentials(path):
                    return path
                logger.warning("unkernel: not mounting %s: it holds your home or Hermes's credentials. "
                               "Start the session in a project directory.", path)
                return ""
        return ""

    def create_environment(self, *, cwd: str, timeout: int, task_id: str = "default",
                           image: Optional[str] = None, container_config: Optional[dict[str, Any]] = None,
                           **kwargs: Any):
        node, major = self._node_status()
        if node is None or major is None or major < MIN_NODE:
            raise _connection_error(
                f"unkernel needs Node {MIN_NODE}+ ({'found Node %s at %s' % (major, node) if node else 'no node on PATH'}).",
                f"Install Node {MIN_NODE}+ ({INSTALL_URL}), or switch terminal.backend.")
        config = container_config or {}
        hermes_defaults = hermes_container_defaults()

        def chosen(key: str) -> Any:
            """A container_config value someone chose (a batch run, or a changed terminal.container_*).

            Core fills container_config from Hermes's Docker-sized defaults for every backend; letting
            those through booted 5120 MiB guests (over the wasm32 limit, so every boot failed) with a
            persistent disk this backend documents as off.
            """
            value = config.get(key)
            if value is None or (key in hermes_defaults and value == hermes_defaults[key]):
                return None
            return value

        mem_mb = int(chosen("container_memory") or self._int("mem_mb"))
        if mem_mb > MAX_MEM_MB:
            logger.warning("unkernel: %s MiB requested, capped at %s MiB (the wasm32 kernel's limit)",
                           mem_mb, MAX_MEM_MB)
            mem_mb = MAX_MEM_MB
        cpus = max(1, min(int(chosen("container_cpu") or self._int("cpus")), MAX_CPUS))
        persistent_choice = chosen("container_persistent")
        persistent_disk = (bool(persistent_choice) if persistent_choice is not None
                           else self._bool("persistent_disk"))

        distro = self._distro(image)
        try:
            package_dir, distro_image = self._resolve_assets(distro)
        except assets.AssetError as exc:
            raise _connection_error(
                f"unkernel cannot get its runtime files: {exc}",
                "Check the network (the first use downloads them), or prepare assets_dir with "
                "`python3 -I unkernel_backend/assets.py fetch --dest DIR`.") from exc

        cwd = os.fspath(cwd) if cwd else ""
        workspace = self._workspace(cwd)

        tools_dir = self._str("tools_dir")
        if tools_dir:
            # A configured tools_dir that is missing is an error, not "boot without tools": a caller
            # that relies on it (execute_code needs python3 from it) must not silently get less.
            tools_dir = os.path.expanduser(tools_dir)
            if not os.path.isdir(tools_dir):
                raise RuntimeError(f"unkernel tools_dir {tools_dir!r} does not exist or is not a "
                                   "directory. Build it first, or unset `tools_dir`.")

        data_disk = ""
        if persistent_disk:
            configured = self._str("sandbox_dir")
            sandbox_dir = os.path.expanduser(configured) if configured else default_sandbox_dir()
            os.makedirs(sandbox_dir, mode=0o700, exist_ok=True)
            data_disk = os.path.join(sandbox_dir, f"{_disk_id(task_id)}.img")

        spec = GuestSpec(package_dir=package_dir, distro_image=distro_image, mem_mb=mem_mb, cpus=cpus,
                         network=self._bool("network"), tools_dir=tools_dir, workspace=workspace,
                         workspace_writable=self._bool("workspace_writable"), data_disk=data_disk)
        argv = node_argv(node, spec, permissions=self._bool("node_permissions"), major=major)
        logger.info("unkernel: booting %s (%s MiB, %s CPU%s, network=%s, workspace=%s)",
                    os.path.basename(distro_image), mem_mb, cpus, "" if cpus == 1 else "s",
                    spec.network, ("rw " if spec.workspace_writable else "ro ") + workspace if workspace else "none")
        backend = UnkernelBackend(lambda: GuestHost(argv, spec.config()), data_disk=data_disk,
                                  workspace=workspace)
        try:
            backend.boot()
        except GuestError as exc:
            backend.close()
            raise _connection_error(f"the unkernel guest did not start: {exc}",
                                    "The next command tries again; `hermes doctor` shows the setup.") from exc
        persist_env = self._terminal_config().get("persistent_shell", True) is not False
        try:
            env = backend.open(cwd=_guest_cwd(cwd, workspace), timeout=timeout, scratch=GUEST_SCRATCH,
                               persistent=persist_env)
        except BaseException:
            backend.close()
            raise
        backend.attach(env)
        if workspace:
            # Docker's declaration of its /workspace bind: Hermes maps a host path at or under the
            # mounted directory (a cwd override, a file tool's path, a recorded cwd) to its guest path.
            env.host_cwd = workspace
            env.host_cwd_mount = GUEST_WORKSPACE
        return env
