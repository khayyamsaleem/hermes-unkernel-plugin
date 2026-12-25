"""The ``unkernel`` terminal backend provider: classification, health checks, env creation."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from typing import Any, Callable, Optional

from agent.terminal_env_provider import TerminalEnvironmentProvider

from .unkernel_env import DEFAULT_GUEST_HOME, UnkernelEnvironment, child_env

logger = logging.getLogger(__name__)

BACKEND_NAME = "unkernel"
INSTALL_URL = "https://unkernel.dev"
#: unkernel publishes date-stamped prereleases (npm `latest` = 0.2.0-261127-3b71fa5), so a pinned
#: version is a dated string. Bump it deliberately; `version: ""` uses whatever is on PATH instead.
DEFAULT_VERSION = "0.2.0-261127-3b71fa5"

#: Settings a user may set (plugin-scoped via `hermes plugins config unkernel`, `terminal.unkernel_*`
#: in config.yaml, or `UNKERNEL_*` in the environment). Declared in plugin.yaml's config_schema.
_SETTINGS = {
    "distro": "alpine",
    "version": DEFAULT_VERSION,
    "mem_mb": 1024,
    "cpus": 2,
    "network": False,
    "mount_workspace": True,
    "workspace_writable": False,
    "persistent_disk": False,
    "sandbox_dir": "",
    "tools_dir": "",
}

#: unkernel's kernel is wasm32: its memory is one WebAssembly.Memory, at most 4 GiB. Asking for more
#: fails the boot ("more than 4 GiB needs the wasm64 (memory64) kernel"), so requests are capped here.
MAX_MEM_MB = 4096

_CONTAINER_KEYS = ("container_memory", "container_cpu", "container_persistent")


def hermes_container_defaults() -> dict[str, Any]:
    """Hermes's own ``terminal.container_*`` defaults, sized for Docker (5120 MiB, persistent).

    Core hands these to every backend in ``container_config`` whether or not anyone set them, so a
    value equal to its default says nothing about what the caller wants.
    """
    try:
        from hermes_cli.config_defaults import DEFAULT_CONFIG
        terminal = DEFAULT_CONFIG.get("terminal") or {}
        return {key: terminal[key] for key in _CONTAINER_KEYS if key in terminal}
    except Exception:
        return {}


def default_sandbox_dir() -> str:
    """Resolve the default persistent-disk directory per call from the active Hermes profile."""
    try:
        import hermes_constants
        return str(hermes_constants.get_hermes_home() / "sandboxes" / "unkernel")
    except Exception:
        hermes_home = os.environ.get("HERMES_HOME", "").strip()
        if hermes_home:
            return os.path.join(os.path.expanduser(hermes_home), "sandboxes", "unkernel")
        return os.path.expanduser("~/.hermes/sandboxes/unkernel")


def unkernel_command(version: str) -> Optional[list[str]]:
    """The argv that starts unkernel: a pinned ``npx`` invocation, or a local install.

    A pinned version keeps an install reproducible; an empty ``version`` means "whatever
    ``unkernel`` is on PATH", which is faster (no npm resolution) and works offline.
    """
    if not version:
        exe = shutil.which("unkernel")
        return [exe] if exe else None
    npx = shutil.which("npx")
    return [npx, "-y", f"unkernel@{version}"] if npx else None


class UnkernelProvider(TerminalEnvironmentProvider):
    """A daemonless local sandbox: an aarch64 Linux guest inside a WebAssembly kernel."""

    name = BACKEND_NAME
    display_name = "unkernel"
    # Commands run in the guest, not on this host, and it has its own filesystem rooted away from
    # ours — so container-style path/cwd handling and host-hint suppression are both correct.
    is_remote = True
    is_container = True
    supports_streams = False
    session_isolated_when_nonpersistent = True

    def __init__(self, get_config: Optional[Callable[..., Any]] = None,
                 set_config: Optional[Callable[..., Any]] = None) -> None:
        self._get_config = get_config
        self._set_config = set_config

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
        try:
            from hermes_cli.config import load_config_readonly
            terminal = load_config_readonly().get("terminal")
            if isinstance(terminal, dict):
                value = terminal.get(f"unkernel_{key}")
                if value is not None:
                    return value
        except Exception:
            pass
        env = os.getenv(f"UNKERNEL_{key.upper()}")
        if env is not None:
            return env
        return _SETTINGS.get(key, default)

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

    # ---- presentation ----------------------------------------------------

    @property
    def description(self) -> str:
        return "Run commands in a WebAssembly-booted aarch64 Linux guest (no Docker, no VM, no cloud)."

    @property
    def env_description(self) -> str:
        # Reaches the system prompt, so the model knows it has an arm64 Linux box, not this Mac —
        # and what to do instead of fighting the guest when the work does not fit it.
        return ("an unkernel guest: Linux (aarch64) inside a WebAssembly kernel, no host filesystem "
                "access, x86_64 binaries will not run. If a task needs x86_64, systemd, a CPU-heavy "
                "build or the network, say so and let the user switch terminal.backend "
                "(docker, modal, daytona, vercel_sandbox, ssh) rather than working around it.")

    @property
    def default_cwd(self) -> str:
        return DEFAULT_GUEST_HOME

    @property
    def skip_container_guards(self) -> bool:
        """Disposable only while isolated from host writes and host loopback.

        A read-only, offline guest cannot damage host files or reach host loopback services, so
        approval prompts are pure noise there; the moment a writable mount or the guest network is
        enabled (guest gateway ``10.0.2.2`` reaches host ``127.0.0.1``), dangerous-command approvals
        stay on.
        """
        writable_mount = self._bool("mount_workspace") and self._bool("workspace_writable")
        return not (writable_mount or self._bool("network"))

    @property
    def strip_env_keys(self) -> frozenset:
        # Never let a model-authored command inside the guest read these off a spawned subprocess.
        return frozenset({"NPM_TOKEN", "NODE_AUTH_TOKEN"})

    @property
    def cache_path_base(self) -> Optional[str]:
        return None

    # ---- health ----------------------------------------------------------

    def is_available(self) -> bool:
        """Cheap and offline: is there a runtime to start unkernel with? No network calls."""
        return unkernel_command(str(self._cfg("version") or "")) is not None

    def check_requirements(self, config: dict[str, Any]) -> bool:
        argv = unkernel_command(str(self._cfg("version") or ""))
        if argv is None:
            logger.error("unkernel backend selected but neither `npx` nor an `unkernel` binary is on "
                         "PATH. Install Node 22+ (or `npm i -g unkernel`): %s", INSTALL_URL)
            return False
        if os.path.basename(argv[0]) == "npx":
            try:
                probe = subprocess.run([argv[0], "--version"], capture_output=True, text=True,
                                       timeout=20, stdin=subprocess.DEVNULL, env=child_env(),
                                       check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                logger.error("unkernel backend selected but `npx --version` failed (%s)", exc)
                return False
            if probe.returncode != 0:
                logger.error("unkernel backend selected but `npx --version` exited %s",
                             probe.returncode)
                return False
        return True

    def probe(self) -> tuple[str, str]:
        if not self.is_available():
            return ("needs_setup", "Neither npx nor an unkernel binary is on PATH.")
        return ("ready", "")

    def setup_instructions(self) -> list[str]:
        argv = unkernel_command(str(self._cfg("version") or ""))
        lines = [f"Runtime: {' '.join(argv)}" if argv
                 else f"Install Node 22+ (for npx) or run `npm i -g unkernel`. {INSTALL_URL}"]
        lines.append("Guest network is OFF by default; `hermes plugins config unkernel` (or "
                     "`terminal.unkernel_network: true`) when commands need apk/apt installs.")
        lines.append("The guest is aarch64-only and has no systemd. For x86_64 payloads, systemd "
                     "services, CPU-heavy builds or container images, use another backend: "
                     "`hermes config set terminal.backend docker` (or modal / daytona / "
                     "vercel_sandbox / ssh), and keep this one for throwaway Linux work.")
        return lines

    def post_setup(self) -> None:
        """Fetch the distro image once so the first real command is not the one that waits."""
        argv = unkernel_command(str(self._cfg("version") or ""))
        if argv is None:
            return
        distro = str(self._cfg("distro") or "alpine")
        logger.info("unkernel: pre-fetching the %s guest image (about 4 MB, one time)", distro)
        try:
            subprocess.run([*argv, "--distro", distro, "--timeout", "180",
                            "--input", "{2}echo ready\\n{1}poweroff\\n"],
                           capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL,
                           env=child_env(), check=False)
        except Exception as exc:  # never fail setup because the mirror is slow
            logger.warning("unkernel: image pre-fetch skipped (%s)", exc)

    def doctor_checks(self) -> list[tuple[bool, str, str]]:
        rows: list[tuple[bool, str, str]] = []
        argv = unkernel_command(str(self._cfg("version") or ""))
        rows.append((bool(argv), "unkernel runtime",
                     " ".join(argv) if argv else f"not found — install Node 22+ ({INSTALL_URL})"))
        cache = os.path.expanduser(os.getenv("UNKERNEL_CACHE_DIR", "~/.cache/unkernel"))
        images = [f for f in os.listdir(cache) for f in [os.path.join(cache, f)] if os.path.isdir(f)]
        cached = [f for d in images for f in os.listdir(d)] if images else []
        rows.append((bool(cached), "unkernel guest image",
                     f"{len(cached)} image(s) in {cache}" if cached
                     else f"not downloaded yet — `hermes plugins config unkernel` then run any command"))
        rows.append((True, "unkernel isolation",
                     "network off, workspace read-only" if not self._bool("network") and not self._bool("workspace_writable")
                     else "network=%s, workspace_writable=%s" % (self._bool("network"), self._bool("workspace_writable"))))
        return rows

    # ---- creation --------------------------------------------------------

    def create_environment(self, *, cwd: str, timeout: int, task_id: str = "default",
                           image: Optional[str] = None, container_config: Optional[dict[str, Any]] = None,
                           **kwargs: Any) -> UnkernelEnvironment:
        argv = unkernel_command(str(self._cfg("version") or ""))
        if argv is None:
            if not str(self._cfg("version") or "").strip():
                raise RuntimeError(
                    "unkernel_version is empty, which means \"use the `unkernel` binary on PATH\", "
                    "and there is none. Either install it (`npm i -g unkernel`) or set a pinned "
                    "version so the backend can run it through npx: "
                    "`hermes plugins config unkernel` → version, or "
                    "`hermes config set terminal.unkernel_version 0.2.0-261127-3b71fa5`.")
            raise RuntimeError(
                f"unkernel {self._cfg('version')} needs Node 22+ so `npx` exists, and none was found "
                f"on PATH. Install Node, or `npm i -g unkernel` and set "
                f"`terminal.unkernel_version` to \"\" to use that copy. {INSTALL_URL}")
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
        cpus = chosen("container_cpu") or self._int("cpus")
        persistent_choice = chosen("container_persistent")
        persistent = (bool(persistent_choice) if persistent_choice is not None
                      else self._bool("persistent_disk"))
        if image:  # a batch run handing this task its own guest image
            distro = image
        else:
            distro = str(self._cfg("distro") or "alpine")
        # Core passes the session's working directory as `cwd`; that is the directory the model
        # means by "here", so mount *it* (read-only) rather than the plugin process's own cwd.
        # `host_cwd` is not forwarded to plugin backends, so `cwd` is the only signal available.
        # os.fspath first: core can hand us a path-like (pathlib.Path, TemporaryDirectory), whose
        # f-string is its repr — that silently produced an unmountable `--mount` argument.
        cwd = os.fspath(cwd) if cwd else ""
        mount_source = cwd if cwd and os.path.isdir(cwd) else os.getcwd()
        configured_sandbox_dir = str(self._cfg("sandbox_dir") or "").strip()
        sandbox_dir = (os.path.expanduser(configured_sandbox_dir) if configured_sandbox_dir
                       else default_sandbox_dir())
        # A configured tools_dir that is missing is an error, not "boot without tools": a caller
        # that relies on it (execute_code needs python3 from it) must not silently get less.
        tools_dir = str(self._cfg("tools_dir") or "").strip()
        if tools_dir:
            tools_dir = os.path.expanduser(tools_dir)
            if not os.path.isdir(tools_dir):
                raise RuntimeError(
                    f"unkernel tools_dir {tools_dir!r} does not exist or is not a directory. "
                    "Build it first, or unset `tools_dir`.")
        return UnkernelEnvironment(
            argv=argv, cwd=cwd, timeout=timeout, task_id=task_id,
            distro=distro, mem_mb=int(mem_mb), cpus=int(cpus), network=self._bool("network"),
            mount_workspace=self._bool("mount_workspace"),
            workspace_writable=self._bool("workspace_writable"),
            persistent_disk=persistent, workspace=mount_source,
            sandbox_dir=sandbox_dir, tools_dir=tools_dir,
        )
