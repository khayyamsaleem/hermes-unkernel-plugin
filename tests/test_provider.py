"""Provider-level tests: settings resolution, classification flags, health rows, argv building."""

from __future__ import annotations

import shutil

import pytest

from _helpers import make_env  # noqa: F401
from unkernel_backend.provider import UnkernelProvider
from unkernel_backend import provider as provider_module
from unkernel_backend.unkernel_env import GUEST_TOOLS, GUEST_WORKSPACE, UnkernelEnvironment


def test_identity_and_classification(provider):
    assert provider.name == "unkernel"
    assert provider.is_remote is True            # commands do not run on this host
    assert provider.is_container is True         # own filesystem, container-style path handling
    assert provider.supports_streams is False    # no exec_prefix: no Bot Desktop inside the guest
    assert provider.session_isolated_when_nonpersistent is True
    assert provider.default_cwd == "/home/user"
    # The model must be told it is on arm64 Linux, not on this Mac.
    assert "aarch64" in provider.env_description
    assert "x86_64" in provider.env_description


def test_skip_container_guards_follows_mount_rw_and_network():
    """Approvals are skipped only while isolated from host writes and host loopback."""
    def make(**cfg):
        return UnkernelProvider(get_config=lambda key, default=None, _c=cfg: _c.get(key, default))

    assert make(mount_workspace=True, workspace_writable=False, network=False).skip_container_guards is True
    assert make(mount_workspace=True, workspace_writable=True, network=False).skip_container_guards is False
    assert make(mount_workspace=False, workspace_writable=True, network=False).skip_container_guards is True
    assert make(mount_workspace=True, workspace_writable=False, network=True).skip_container_guards is False
    assert make(mount_workspace=False, workspace_writable=False, network=True).skip_container_guards is False


def test_settings_precedence(monkeypatch):
    """plugin config → terminal.unkernel_* → UNKERNEL_* → default."""
    monkeypatch.setenv("UNKERNEL_DISTRO", "debian")
    from_env = UnkernelProvider()
    assert from_env._cfg("distro") == "debian", "env var layer"

    from_config = UnkernelProvider(get_config=lambda key, default=None: {"distro": "none"}.get(key, default))
    assert from_config._cfg("distro") == "none", "plugin config beats the env var"

    monkeypatch.delenv("UNKERNEL_DISTRO")
    assert UnkernelProvider()._cfg("distro") == "alpine", "fallback default"


def test_unkernel_command_prefers_path_when_unpinned(monkeypatch):
    """`version: ""` uses a local install (fast, offline); a pinned version goes through npx."""
    monkeypatch.setattr(provider_module.shutil, "which",
                        lambda name: {"unkernel": "/usr/local/bin/unkernel",
                                      "npx": "/usr/bin/npx"}.get(name))
    assert provider_module.unkernel_command("") == ["/usr/local/bin/unkernel"]
    assert provider_module.unkernel_command("0.2.0-261127-3b71fa5") == \
        ["/usr/bin/npx", "-y", "unkernel@0.2.0-261127-3b71fa5"]

    monkeypatch.setattr(provider_module.shutil, "which", lambda name: None)
    assert provider_module.unkernel_command("") is None
    assert provider_module.unkernel_command("1.2.3") is None


def test_is_available_and_doctor_rows(provider):
    assert provider.is_available() is True
    assert provider.probe()[0] in ("ready", "needs_setup")
    rows = provider.doctor_checks()
    assert rows and all(len(r) == 3 for r in rows)
    labels = " ".join(r[1] for r in rows)
    assert "runtime" in labels and "image" in labels and "isolation" in labels


def test_setup_instructions_name_the_wall(provider):
    text = " ".join(provider.setup_instructions())
    assert "aarch64" in text and "network" in text.lower()


def test_create_environment_passes_settings(monkeypatch, provider):
    monkeypatch.setattr(provider_module, "UnkernelEnvironment",
                        lambda **kw: UnkernelEnvironment(argv=["/bin/true"], cwd="/home/user",
                                                        timeout=60, task_id=kw["task_id"], **{
                                                            k: v for k, v in kw.items()
                                                            if k in ("distro", "mem_mb", "cpus", "network",
                                                                     "mount_workspace", "workspace_writable",
                                                                     "persistent_disk", "workspace", "sandbox_dir")}))
    env = provider.create_environment(cwd="/home/user", timeout=60, task_id="t1",
                                      container_config={"container_cpu": 4, "container_memory": 2048})
    assert env._cpus == 4 and env._mem_mb == 2048, "container_config overrides the defaults"


def test_pathlike_cwd_does_not_leak_its_repr(provider, tmp_path):
    """Core can pass a path-like cwd (pathlib.Path, TemporaryDirectory); its f-string is a repr.

    A repr in the --mount argument makes unkernel mount nothing, silently, and every command then
    runs in /home/user with no workspace — which is exactly how this was found.
    """
    import pathlib
    env = provider.create_environment(cwd=tmp_path, timeout=60, task_id="t2")   # tmp_path is a Path
    assert isinstance(env._workspace, str)
    assert "TemporaryDirectory" not in " ".join(env._flags())
    assert "PosixPath" not in " ".join(env._flags())
    assert f"{tmp_path}:{GUEST_WORKSPACE}:ro" in env._flags() or \
           f"{pathlib.Path(tmp_path)}:{GUEST_WORKSPACE}:ro" in env._flags()
    assert env.cwd == GUEST_WORKSPACE


def test_environment_flags():
    env = make_env(network=False, mount_workspace=True, workspace="/tmp/ws", workspace_writable=False)
    flags = env._flags()
    assert "--no-net" in flags
    assert f"/tmp/ws:{GUEST_WORKSPACE}:ro" in flags

    env = make_env(network=True, mount_workspace=True, workspace="/tmp/ws", workspace_writable=True)
    flags = env._flags()
    assert "--no-net" not in flags
    assert f"/tmp/ws:{GUEST_WORKSPACE}" in flags, "writable mount must not carry :ro"

    env = make_env(persistent_disk=True)
    assert "--data" in env._flags()


def test_host_workspace_cwd_maps_into_the_mount(monkeypatch):


    env = make_env(mount_workspace=True, workspace="/Users/me/proj")
    assert env._guest_path("/Users/me/proj") == GUEST_WORKSPACE
    assert env._guest_path("/Users/me/proj/src") == f"{GUEST_WORKSPACE}/src"
    assert env._guest_path("relative") == "/home/user/relative"
    assert env._guest_path("") == ""
    # with no mount, host paths are not reachable and must not be silently rewritten
    env = make_env(mount_workspace=False)
    assert env._guest_path("/Users/me/proj") == "/Users/me/proj"


def test_no_host_filesystem_fast_path():
    assert UnkernelEnvironment.uses_host_filesystem is False
    assert UnkernelEnvironment.cleanup_stops_processes is True


def test_sandbox_dir_resolves_per_call_from_active_profile(monkeypatch, tmp_path):
    """Two profiles with the same task_id must not share a persistent guest disk."""
    import os
    import hermes_constants

    monkeypatch.setattr(provider_module.shutil, "which",
                        lambda name: "/usr/bin/npx" if name == "npx" else None)
    prov = UnkernelProvider(
        get_config=lambda key, default=None: {"version": "9.9.9", "persistent_disk": True}.get(key, default)
    )

    profile_a = tmp_path / "profiles" / "alpha"
    profile_b = tmp_path / "profiles" / "beta"

    tok_a = hermes_constants.set_hermes_home_override(profile_a)
    try:
        env_a = prov.create_environment(cwd=str(tmp_path), timeout=60, task_id="default")
        flags_a = env_a._flags()
    finally:
        hermes_constants.reset_hermes_home_override(tok_a)

    tok_b = hermes_constants.set_hermes_home_override(profile_b)
    try:
        env_b = prov.create_environment(cwd=str(tmp_path), timeout=60, task_id="default")
        flags_b = env_b._flags()
    finally:
        hermes_constants.reset_hermes_home_override(tok_b)

    assert env_a._sandbox_dir == str(profile_a / "sandboxes" / "unkernel")
    assert env_b._sandbox_dir == str(profile_b / "sandboxes" / "unkernel")
    disk_a = flags_a[flags_a.index("--data") + 1]
    disk_b = flags_b[flags_b.index("--data") + 1]
    assert disk_a == os.path.join(str(profile_a / "sandboxes" / "unkernel"), "default.img")
    assert disk_b == os.path.join(str(profile_b / "sandboxes" / "unkernel"), "default.img")
    assert disk_a != disk_b


def test_sandbox_dir_honors_explicit_override_and_sanitizes_task_id(monkeypatch, tmp_path):
    import os

    monkeypatch.setattr(provider_module.shutil, "which",
                        lambda name: "/usr/bin/npx" if name == "npx" else None)
    custom = tmp_path / "custom-disks"
    prov = UnkernelProvider(
        get_config=lambda key, default=None: {
            "version": "9.9.9",
            "persistent_disk": True,
            "sandbox_dir": str(custom),
        }.get(key, default)
    )
    env = prov.create_environment(cwd=str(tmp_path), timeout=60, task_id="../escape/task")
    flags = env._flags()
    disk = flags[flags.index("--data") + 1]
    assert os.path.dirname(disk) == str(custom)
    assert ".." not in os.path.basename(disk)


def test_tools_dir_is_mounted_read_only_even_with_a_writable_workspace():
    env = make_env(mount_workspace=True, workspace="/tmp/ws", workspace_writable=True, tools_dir="/tmp/tools")
    flags = env._flags()
    assert f"/tmp/tools:{GUEST_TOOLS}:ro" in flags
    assert f"/tmp/ws:{GUEST_WORKSPACE}" in flags, "the workspace keeps its own (writable) mode"

    assert not any(GUEST_TOOLS in f for f in make_env()._flags()), "no tools_dir, no tools mount"


def test_create_environment_passes_an_existing_tools_dir(tmp_path):
    tools = tmp_path / "tools"
    (tools / "bin").mkdir(parents=True)
    prov = UnkernelProvider(get_config=lambda key, default=None: {
        "version": "9.9.9", "tools_dir": str(tools)}.get(key, default))
    env = prov.create_environment(cwd=str(tmp_path), timeout=60, task_id="t-tools")
    assert env._tools_dir == str(tools)
    assert f"{tools}:{GUEST_TOOLS}:ro" in env._flags()


def test_a_missing_tools_dir_fails_closed(tmp_path):
    """A configured tools_dir that is gone must not boot a guest without it (execute_code would
    then find no python3 and the cause would be invisible)."""
    prov = UnkernelProvider(get_config=lambda key, default=None: {
        "version": "9.9.9", "tools_dir": str(tmp_path / "missing")}.get(key, default))
    with pytest.raises(RuntimeError, match="tools_dir"):
        prov.create_environment(cwd=str(tmp_path), timeout=60, task_id="t-missing")


def test_hermes_container_defaults_do_not_override_the_backend(monkeypatch, provider):
    """Core sends Hermes's Docker-sized defaults to every backend. They must not win: 5120 MiB is over
    the wasm32 limit (every boot failed) and container_persistent=True would add a data disk."""
    monkeypatch.setattr(provider_module, "hermes_container_defaults", lambda: {
        "container_memory": 5120, "container_cpu": 1, "container_persistent": True})
    env = provider.create_environment(cwd="/home/user", timeout=60, task_id="t-defaults", container_config={
        "container_memory": 5120, "container_cpu": 1, "container_persistent": True})
    assert (env._mem_mb, env._cpus, env._persistent) == (512, 2, False), "the backend's own settings"


def test_chosen_container_values_still_apply_and_memory_is_capped(monkeypatch, provider):
    monkeypatch.setattr(provider_module, "hermes_container_defaults", lambda: {
        "container_memory": 5120, "container_cpu": 1, "container_persistent": True})
    env = provider.create_environment(cwd="/home/user", timeout=60, task_id="t-chosen", container_config={
        "container_memory": 8192, "container_cpu": 3, "container_persistent": False})
    assert env._mem_mb == provider_module.MAX_MEM_MB, "capped at the wasm32 limit"
    assert env._cpus == 3 and env._persistent is False
