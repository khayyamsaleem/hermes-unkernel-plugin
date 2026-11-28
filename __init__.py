"""Directory-install shim for Hermes.

`hermes plugins install khayyamsaleem/hermes-unkernel-plugin` copies this tree into
`~/.hermes/plugins/unkernel/` and loads the directory beside `plugin.yaml`, looking for
`register()` here. The code lives in the `unkernel_backend` package, so put this directory on
`sys.path` and re-export from it.
"""

from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from unkernel_backend import (  # noqa: E402,F401
    DEFAULT_VERSION,
    UnkernelEnvironment,
    UnkernelProvider,
    register,
)

__all__ = ["DEFAULT_VERSION", "UnkernelEnvironment", "UnkernelProvider", "register"]
