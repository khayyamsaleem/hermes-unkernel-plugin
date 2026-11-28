"""Test helpers: make the backend package importable and build fake-backed environments."""

from __future__ import annotations

import os
import sys

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
PLUGIN_DIR = os.path.dirname(TESTS_DIR)

for path in (TESTS_DIR, PLUGIN_DIR, os.path.join(PLUGIN_DIR, "bench")):
    if path not in sys.path:
        sys.path.insert(0, path)

import _bootstrap  # noqa: E402

_bootstrap.load()

from unkernel_backend.unkernel_env import UnkernelEnvironment  # noqa: E402

FAKE_GUEST = os.path.join(TESTS_DIR, "fake_guest.py")


def make_provider():
    """A provider with the default settings (no plugin config store available in tests)."""
    from unkernel_backend.provider import UnkernelProvider

    return UnkernelProvider()


def make_env(**overrides) -> UnkernelEnvironment:
    """An environment backed by the fake console instead of a real guest."""
    settings = dict(distro="alpine", mem_mb=256, cpus=1, network=False, mount_workspace=False,
                    workspace_writable=False, persistent_disk=False, workspace="/tmp",
                    sandbox_dir="/tmp/unkernel-test")
    settings.update(overrides)
    return UnkernelEnvironment(argv=[sys.executable, FAKE_GUEST], cwd="/home/user", timeout=10,
                               task_id="test", **settings)
