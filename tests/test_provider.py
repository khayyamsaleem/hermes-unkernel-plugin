"""Provider-level tests: settings, classification, health rows, and what create_environment boots."""

from __future__ import annotations

import os

import pytest

from _helpers import make_provider
from unkernel_backend import backend as backend_module
from unkernel_backend import provider as provider_module
from unkernel_backend.backend import GUEST_TOOLS, GUEST_WORKSPACE, HOST_SCRIPT, GuestSpec, node_argv
from unkernel_backend.provider import UnkernelProvider


class Recorder:
    """Stands in for UnkernelBackend: records the host argv and config it would boot."""

    last: "Recorder | None" = None

    def __init__(self, make_host, data_disk=None):
        self.host = make_host()
        self.data_disk = data_disk
        self.opened = None
        Recorder.last = self

    def boot(self):
        return self.host

    def open(self, **kwargs):
        self.opened = kwargs
        return object()

    def attach(self, env):
        pass

    def close(self):
        pass


class FakeHost:
    def __init__(self, argv, config):
        self.argv, self.config = argv, config


@pytest.fixture
def stubbed(monkeypatch, tmp_path):
    """Node 26 on PATH, verified assets in tmp_path, and no real boot."""
    package = tmp_path / "pkg"
    package.mkdir()
    image = tmp_path / "debian.erofs"
    image.write_bytes(b"x")
    monkeypatch.setattr(provider_module, "find_node", lambda: "/usr/bin/node")
    monkeypatch.setattr(provider_module, "node_major", lambda node: 26)
    monkeypatch.setattr(provider_module.assets, "package_dir", lambda version, **kw: str(package))
    monkeypatch.setattr(provider_module.assets, "distro_image", lambda version, name, **kw: str(image))
    monkeypatch.setattr(provider_module, "UnkernelBackend", Recorder)
    monkeypatch.setattr(provider_module, "GuestHost", FakeHost)
    monkeypatch.setattr(UnkernelProvider, "_terminal_config", staticmethod(lambda: {}))
    for key in list(os.environ):
        if key.startswith("UNKERNEL_"):
            monkeypatch.delenv(key)
    return {"package": str(package), "image": str(image), "tmp": tmp_path}


def created(**settings):
    provider = make_provider(**settings)
    return provider, provider.create_environment


def test_identity_and_classification():
    provider = make_provider()
    assert provider.name == "unkernel"
    assert provider.is_remote is True
    assert provider.is_container is True
    assert provider.supports_streams is False
    assert provider.session_isolated_when_nonpersistent is True
    assert provider.default_cwd == "/home/user"
    assert "aarch64" in provider.env_description and "x86_64" in provider.env_description


def test_skip_container_guards_follows_mount_rw_and_network():
    """Approvals are skipped only while isolated from host writes and host loopback."""
    def guards(**cfg):
        return make_provider(**cfg).skip_container_guards

    assert guards(mount_workspace=True, workspace_writable=False, network=False) is True
    assert guards(mount_workspace=True, workspace_writable=True, network=False) is False
    assert guards(mount_workspace=False, workspace_writable=True, network=False) is True
    assert guards(mount_workspace=True, workspace_writable=False, network=True) is False


def test_settings_precedence(monkeypatch):
    """plugin config → terminal.unkernel_* → UNKERNEL_* → default."""
    monkeypatch.setattr(UnkernelProvider, "_terminal_config", staticmethod(lambda: {"unkernel_mem_mb": 700}))
    monkeypatch.setenv("UNKERNEL_MEM_MB", "600")
    monkeypatch.setenv("UNKERNEL_CPUS", "3")
    assert make_provider(mem_mb=800)._int("mem_mb") == 800
    assert make_provider()._int("mem_mb") == 700
    assert make_provider()._int("cpus") == 3
    monkeypatch.delenv("UNKERNEL_CPUS")
    assert make_provider()._int("cpus") == 1
    assert make_provider()._str("distro") == "debian"


def test_boot_config_and_permission_flags(stubbed):
    _, create = created(tools_dir=str(stubbed["tmp"]), mount_workspace=False)
    create(cwd="/home/user", timeout=60, task_id="t1")
    host = Recorder.last.host
    config = host.config
    assert config["package_dir"] == os.path.realpath(stubbed["package"])
    assert config["distro_image"] == os.path.realpath(stubbed["image"])
    assert config["network"] is False and config["data_disk"] is None
    assert config["mounts"] == [{"host": os.path.realpath(stubbed["tmp"]), "guest": GUEST_TOOLS, "read_only": True}]
    assert "command -v bash" in config["setup"] and "~/.local/bin" in config["setup"]
    argv = host.argv
    assert argv[0] == "/usr/bin/node" and argv[-1] == HOST_SCRIPT
    assert "--permission" in argv and "--allow-worker" in argv
    assert "--allow-net" not in argv
    assert not any(a.startswith("--allow-fs-write") for a in argv)
    assert not any(a.startswith("--allow-child-process") or a.startswith("--allow-addons") for a in argv)
    reads = {a.split("=", 1)[1] for a in argv if a.startswith("--allow-fs-read=")}
    assert reads == {os.path.realpath(p) for p in (HOST_SCRIPT, stubbed["package"], stubbed["image"], str(stubbed["tmp"]))}
    assert Recorder.last.opened["cwd"] == "/home/user"
    assert Recorder.last.opened["scratch"] == "/tmp"


def test_network_and_writable_workspace_widen_the_allowlist(stubbed):
    workspace = stubbed["tmp"] / "ws"
    workspace.mkdir()
    _, create = created(network=True, workspace_writable=True)
    create(cwd=str(workspace), timeout=60)
    argv = Recorder.last.host.argv
    assert "--allow-net" in argv
    assert f"--allow-fs-write={os.path.realpath(workspace)}" in argv
    assert Recorder.last.host.config["mounts"][0] == {"host": os.path.realpath(workspace), "guest": GUEST_WORKSPACE, "read_only": False}
    assert Recorder.last.opened["cwd"] == GUEST_WORKSPACE


def test_net_permission_only_where_node_has_it():
    spec = GuestSpec(package_dir="/p", distro_image="/i", mem_mb=512, cpus=1, network=True)
    assert "--allow-net" not in node_argv("node", spec, permissions=True, major=24)   # unknown flag there
    assert "--allow-net" in node_argv("node", spec, permissions=True, major=25)
    plain = node_argv("node", spec, permissions=False, major=26)
    assert "--permission" not in plain and plain[-1] == HOST_SCRIPT


def test_node_permissions_can_be_turned_off(stubbed):
    _, create = created(node_permissions=False)
    create(cwd="/home/user", timeout=60)
    assert "--permission" not in Recorder.last.host.argv


def test_workspace_is_only_a_real_host_directory_and_never_root(stubbed):
    _, create = created()
    create(cwd="/home/user", timeout=60)                  # a guest path: nothing to mount
    assert Recorder.last.host.config["mounts"] == []
    create(cwd="/", timeout=60)
    assert Recorder.last.host.config["mounts"] == []
    assert Recorder.last.opened["cwd"] == "/home/user"     # an unmounted host dir means nothing inside


def test_host_workspace_cwd_maps_into_the_mount(stubbed):
    workspace = stubbed["tmp"] / "ws"
    (workspace / "a" / "b").mkdir(parents=True)
    provider = make_provider()
    assert provider._guest_cwd(str(workspace / "a" / "b"), str(workspace)) == f"{GUEST_WORKSPACE}/a/b"
    assert provider._guest_cwd(str(workspace), str(workspace)) == GUEST_WORKSPACE
    assert provider._guest_cwd("~", "") == "/home/user"
    assert provider._guest_cwd("proj", "") == "/home/user/proj"
    assert provider._guest_cwd("/tmp/x", "") == "/tmp/x"


def test_distro_and_image_override_are_validated(stubbed):
    provider, create = created()
    assert provider._distro(None) == "debian"
    assert provider._distro("alpine") == "alpine"
    with pytest.raises(ValueError, match="not one of"):
        provider._distro("ubuntu")
    with pytest.raises(ValueError, match="not one of"):
        provider._distro("https://example.com/evil.erofs")
    with pytest.raises(ValueError, match="not a file"):
        provider._distro("/no/such/image.erofs")
    assert provider._distro(stubbed["image"]) == stubbed["image"]


def test_unpinned_version_needs_explicit_trust(stubbed):
    provider = make_provider(version="9.9.9")
    with pytest.raises(Exception, match="no recorded hashes"):
        provider._distro(None)
    assert provider.check_requirements({}) is False


def test_a_missing_tools_dir_fails_closed(stubbed):
    _, create = created(tools_dir=str(stubbed["tmp"] / "missing"))
    with pytest.raises(RuntimeError, match="tools_dir"):
        create(cwd="/home/user", timeout=60)


def test_persistent_disk_is_per_task_and_its_directory_is_writable(stubbed):
    sandboxes = stubbed["tmp"] / "sandboxes"
    _, create = created(persistent_disk=True, sandbox_dir=str(sandboxes))
    create(cwd="/home/user", timeout=60, task_id="../odd task/id")
    config = Recorder.last.host.config
    assert config["data_disk"].startswith(os.path.realpath(sandboxes) + os.sep)
    assert ".." not in os.path.basename(config["data_disk"]) and "/" not in os.path.basename(config["data_disk"])
    assert "/data/user" in config["setup"]
    argv = Recorder.last.host.argv
    assert f"--allow-fs-write={os.path.realpath(sandboxes)}" in argv
    # Node's permission model refuses fsync, which the guest's block device needs: the preload stubs
    # it in every thread, and the backend fsyncs the image itself once the guest is down.
    from unkernel_backend.backend import NOFSYNC_PRELOAD
    assert f"--import={NOFSYNC_PRELOAD}" in argv and f"--allow-fs-read={os.path.realpath(NOFSYNC_PRELOAD)}" in argv
    assert Recorder.last.data_disk == config["data_disk"]


def test_no_fsync_preload_without_a_data_disk(stubbed):
    _, create = created()
    create(cwd="/home/user", timeout=60)
    assert not any(a.startswith("--import=") for a in Recorder.last.host.argv)


def test_hermes_container_defaults_do_not_override_the_backend(monkeypatch, stubbed):
    monkeypatch.setattr(provider_module, "hermes_container_defaults",
                        lambda: {"container_memory": 5120, "container_cpu": 1, "container_persistent": True})
    _, create = created(mem_mb=1536, cpus=2)
    create(cwd="/home/user", timeout=60,
           container_config={"container_memory": 5120, "container_cpu": 1, "container_persistent": True})
    config = Recorder.last.host.config
    assert config["mem_mb"] == 1536 and config["cpus"] == 2 and config["data_disk"] is None


def test_chosen_container_values_still_apply_and_are_capped(monkeypatch, stubbed):
    monkeypatch.setattr(provider_module, "hermes_container_defaults",
                        lambda: {"container_memory": 5120, "container_cpu": 1, "container_persistent": True})
    _, create = created()
    create(cwd="/home/user", timeout=60, container_config={"container_memory": 8192, "container_cpu": 64})
    config = Recorder.last.host.config
    assert config["mem_mb"] == provider_module.MAX_MEM_MB and config["cpus"] == provider_module.MAX_CPUS


def test_old_node_is_a_connection_error(monkeypatch, stubbed):
    monkeypatch.setattr(provider_module, "node_major", lambda node: 20)
    _, create = created()
    with pytest.raises(Exception, match="Node 24"):
        create(cwd="/home/user", timeout=60)


def test_doctor_rows_report_runtime_pins_files_and_confinement(stubbed):
    rows = {label: (ok, detail) for ok, label, detail in make_provider().doctor_checks()}
    assert rows["unkernel runtime"][0] is True
    assert rows["unkernel version"][0] is True and "recorded" in rows["unkernel version"][1]
    assert rows["unkernel files (verified)"][0] is True
    assert rows["unkernel host confinement"][0] is True and "no sockets" in rows["unkernel host confinement"][1]


def test_backend_flags_reach_hermes():
    from unkernel_backend.backend import UnkernelBackend
    from agent.terminal_env_provider import ScriptBackend
    assert issubclass(UnkernelBackend, ScriptBackend)
    assert backend_module.MIN_NODE == 24
