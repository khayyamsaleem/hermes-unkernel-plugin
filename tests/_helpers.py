"""Test and bench helpers: make Hermes and the backend package importable, build providers and
fake-backed guests. The checkout of Hermes is ``HERMES_AGENT_REPO``, or the installed one."""

from __future__ import annotations

import os
import sys

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
PLUGIN_DIR = os.path.dirname(TESTS_DIR)

AGENT_REPO = os.environ.get("HERMES_AGENT_REPO", os.path.expanduser("~/.hermes/hermes-agent"))

for path in (AGENT_REPO, PLUGIN_DIR, TESTS_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

from unkernel_backend.host import GuestHost  # noqa: E402

FAKE_HOST = os.path.join(TESTS_DIR, "fake_host.py")


def make_provider(**settings):
    """A provider whose plugin config store holds *settings*; ``session_cwd`` is Hermes's record of
    the session's directory (``ctx.session_cwd()``)."""
    from unkernel_backend.provider import UnkernelProvider

    session_cwd = settings.pop("session_cwd", "")
    return UnkernelProvider(get_config=lambda key, default=None: settings.get(key, default),
                            session_cwd=lambda: str(session_cwd))


def make_host(ready_timeout: float = 20.0, **config) -> GuestHost:
    """A :class:`GuestHost` driving the fake host (programs run on this machine) instead of a guest."""
    return GuestHost([sys.executable, FAKE_HOST], config, ready_timeout=ready_timeout)
