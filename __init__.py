"""Directory-install shim for Hermes.

`hermes plugins install khayyamsaleem/hermes-unkernel-plugin` copies this tree into the profile's
`plugins/unkernel/` and imports the directory as a package (``hermes_plugins.unkernel``, with a
per-profile suffix when another profile claimed that name first), looking for `register()` here. The
code lives in the `unkernel_backend` subpackage and is imported relatively, so every profile in a
multiplexed gateway gets its own copy: an absolute `import unkernel_backend` would hand all of them
whichever copy a process imported first.
"""

from __future__ import annotations

if __package__:
    from .unkernel_backend import DEFAULT_VERSION, UnkernelBackend, UnkernelProvider, register
else:  # imported as a top-level module (not how Hermes loads it): use this directory as a path entry
    import os
    import sys

    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    from unkernel_backend import DEFAULT_VERSION, UnkernelBackend, UnkernelProvider, register  # noqa: E402

__all__ = ["DEFAULT_VERSION", "UnkernelBackend", "UnkernelProvider", "register"]
