"""Shared fixtures. `_helpers` does the import bootstrapping; it must load first."""

from __future__ import annotations

import os
import sys

import pytest

# importlib import mode does not put this directory on sys.path, so make `_helpers` findable first.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _helpers import make_host  # noqa: E402


@pytest.fixture
def host():
    guest = make_host()
    guest.start()
    yield guest
    guest.close()
