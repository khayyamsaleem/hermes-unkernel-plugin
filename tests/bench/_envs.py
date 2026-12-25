"""Environments for the benches, built the way the terminal tool builds them.

Every bench goes through ``terminal_backends.backends._create_environment``, the factory Hermes's
terminal tool calls, so what is measured is what a session gets: Hermes's own shell machinery (login
snapshot, cwd and env tracking, timeouts, output capture) on top of the backend. The Docker builder
is Hermes's built-in one, which makes it the comparison: same factory, same machinery, a different
sandbox underneath.

Settings for the unkernel side come from the arguments, then ``UNKERNEL_ASSETS_DIR`` /
``UNKERNEL_CACHE_DIR`` when set (so a prepared asset directory is used instead of the cache).
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from _helpers import make_provider  # noqa: E402  (puts Hermes and the plugin on sys.path)

DEFAULTS = {"distro": "debian", "mem_mb": 1024, "cpus": 2, "network": False,
            "mount_workspace": False}
DOCKER_IMAGE = os.environ.get("BENCH_DOCKER_IMAGE", "debian:trixie-slim")


def provider(**settings):
    merged = dict(DEFAULTS)
    for key, env in (("assets_dir", "UNKERNEL_ASSETS_DIR"), ("cache_dir", "UNKERNEL_CACHE_DIR")):
        if os.environ.get(env):
            merged[key] = os.environ[env]
    merged.update(settings)
    return make_provider(**merged)


def unkernel(cwd: str = "/home/user", timeout: int = 180, task_id: str = "bench", **settings):
    """A guest through Hermes's factory, with the provider registered under *settings*."""
    from agent import terminal_env_registry as registry
    from terminal_backends.backends import _create_environment

    registry.register_provider(provider(**settings))
    return _create_environment(env_type="unkernel", image="", cwd=str(cwd), timeout=timeout, task_id=task_id)


def docker(cpus: int = 2, mem_mb: int = 1024, timeout: int = 180, task_id: str = "bench-docker"):
    """Hermes's built-in Docker backend at the same limits, with no host mount and nothing kept."""
    from terminal_backends.backends import _create_environment

    cc = {"container_cpu": cpus, "container_memory": mem_mb, "container_disk": 0,
          "container_persistent": False, "docker_mount_cwd_to_workspace": False,
          "docker_orphan_reaper": False}
    return _create_environment(env_type="docker", image=DOCKER_IMAGE, cwd="/root", timeout=timeout,
                               container_config=cc, task_id=task_id)


def host_pid(env) -> int | None:
    """The Node process hosting an unkernel guest (None for other backends)."""
    host = getattr(getattr(env, "_backend", None), "_host", None)
    proc = getattr(host, "_proc", None)
    return getattr(proc, "pid", None)
