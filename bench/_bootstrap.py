"""Import bootstrap for benches and tests: put this repo on `sys.path` and load the package.

The code lives in the `unkernel_backend` package; the repository directory itself has a hyphenated
name and is not importable, which is why the shim/package split exists.
"""

from __future__ import annotations

import os
import sys

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT_REPO = os.environ.get("HERMES_AGENT_REPO", os.path.expanduser("~/.hermes/hermes-agent"))


def load():
    """Make ``agent.*``/``hermes_cli.*`` and ``unkernel_backend`` importable; return the package."""
    for path in (AGENT_REPO, PLUGIN_DIR):
        if path not in sys.path:
            sys.path.insert(0, path)
    import unkernel_backend
    return unkernel_backend
