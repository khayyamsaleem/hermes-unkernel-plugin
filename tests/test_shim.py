"""The install shim, loaded the way Hermes loads a directory plugin (``hermes_cli.plugins_loader``)."""

from __future__ import annotations

import shutil
import sys
import types
from pathlib import Path

import pytest

from _helpers import PLUGIN_DIR

loader = pytest.importorskip("hermes_cli.plugins_loader", reason="needs Hermes importable")

RUNTIME = ("plugin.yaml", "__init__.py", "unkernel_backend", "skills")


def _install(dest: Path) -> Path:
    dest.mkdir(parents=True)
    for name in RUNTIME:
        source = Path(PLUGIN_DIR) / name
        if source.is_dir():
            shutil.copytree(source, dest / name, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(source, dest / name)
    return dest


def test_each_profile_copy_runs_its_own_code(tmp_path, monkeypatch):
    # A multiplexed gateway imports every profile's plugins into one process. A copy that resolved
    # `unkernel_backend` absolutely would run whatever version that process imported first; here an
    # older install's package is already in sys.modules.
    stale = types.ModuleType("unkernel_backend")
    monkeypatch.setitem(sys.modules, "unkernel_backend", stale)
    a = _install(tmp_path / "home-a" / "plugins" / "unkernel")
    b = _install(tmp_path / "home-b" / "plugins" / "unkernel")
    first = loader.load_package(a, "hermes_plugins.unkernel_shim_a")
    second = loader.load_package(b, "hermes_plugins.unkernel_shim_b")
    try:
        assert first.UnkernelProvider is not second.UnkernelProvider
        assert sys.modules["unkernel_backend"] is stale
        host_a = sys.modules["hermes_plugins.unkernel_shim_a.unkernel_backend.backend"].HOST_SCRIPT
        host_b = sys.modules["hermes_plugins.unkernel_shim_b.unkernel_backend.backend"].HOST_SCRIPT
        assert host_a.startswith(str(a)) and host_b.startswith(str(b))
    finally:
        for name in [m for m in sys.modules if m.startswith("hermes_plugins.unkernel_shim_")]:
            sys.modules.pop(name, None)
