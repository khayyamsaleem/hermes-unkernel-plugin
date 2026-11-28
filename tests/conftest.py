"""Shared fixtures. `_helpers` does the import bootstrapping; it must load first."""

from __future__ import annotations

import os
import sys

import pytest

# importlib import mode does not put this directory on sys.path, so make `_helpers` findable first.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _helpers import make_env  # noqa: E402,F401  (re-exported for tests)
from unkernel_backend.provider import UnkernelProvider  # noqa: E402


@pytest.fixture
def env():
    environment = make_env()
    yield environment
    environment.cleanup()


@pytest.fixture
def provider():
    def get_config(key, default=None):
        return {"distro": "alpine", "version": "9.9.9", "mem_mb": 512, "cpus": 2}.get(key, default)

    return UnkernelProvider(get_config=get_config)
