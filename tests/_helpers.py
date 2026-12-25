"""Test helpers: make the backend package importable and build fake-backed guests."""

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

from unkernel_backend.host import GuestHost  # noqa: E402

FAKE_HOST = os.path.join(TESTS_DIR, "fake_host.py")


def make_provider(**settings):
    """A provider whose plugin config store holds *settings*."""
    from unkernel_backend.provider import UnkernelProvider

    if not settings:
        return UnkernelProvider()
    return UnkernelProvider(get_config=lambda key, default=None: settings.get(key, default))


def make_host(ready_timeout: float = 20.0, **config) -> GuestHost:
    """A :class:`GuestHost` driving the fake host (programs run on this machine) instead of a guest."""
    return GuestHost([sys.executable, FAKE_HOST], config, ready_timeout=ready_timeout)
