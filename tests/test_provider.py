"""Provider-level tests: settings, classification, health rows, and what create_environment boots."""

from __future__ import annotations

import os
import types

import pytest

from _helpers import make_provider
from unkernel_backend import backend as backend_module
from unkernel_backend import provider as provider_module
from unkernel_backend.backend import (GUEST_TOOLS, GUEST_WORKSPACE, HOST_SCRIPT, NOFSYNC_PRELOAD, GuestSpec,
                                      UnkernelBackend, guest_path, node_argv)
from unkernel_backend.host import GuestError
from unkernel_backend.provider import UnkernelProvider, _disk_id, _guest_cwd


class Recorder:
    """Stands in for UnkernelBackend: records the host argv and config it would boot."""

    last: "Recorder | None" = None

    def __init__(self, make_host, data_disk="", workspace=""):
        self.host = make_host()
        self.data_disk = data_disk
        self.workspace = workspace
        self.opened = None
        Recorder.last = self

    def boot(self):
        return self.host

    def open(self, **kwargs):
        self.opened = kwargs
        return types.SimpleNamespace()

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
    _, create = created(tools_dir=str(stubbed["tmp"]))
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
    _, create = created(network=True, mount_workspace=True, workspace_writable=True)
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


def mounts():
    return [m["host"] for m in Recorder.last.host.config["mounts"]]


def test_no_host_directory_is_mounted_unless_asked_for(stubbed):
    _, create = created(session_cwd=stubbed["tmp"])
    env = create(cwd=str(stubbed["tmp"]), timeout=60)
    assert mounts() == [] and not hasattr(env, "host_cwd")
    assert Recorder.last.opened["cwd"] == "/home/user"     # an unmounted host dir means nothing inside


@pytest.mark.parametrize("handed", ["/home/user", ""])
def test_the_session_directory_is_mounted_read_only(stubbed, handed):
    """Hermes hands this backend its default cwd in place of a host path under /Users or /home; its
    record of the session (ctx.session_cwd) still names that directory."""
    workspace = stubbed["tmp"] / "project"
    workspace.mkdir()
    _, create = created(mount_workspace=True, session_cwd=workspace)
    env = create(cwd=handed, timeout=60)
    assert Recorder.last.host.config["mounts"] == [
        {"host": os.path.realpath(workspace), "guest": GUEST_WORKSPACE, "read_only": True}]
    assert not any(a.startswith("--allow-fs-write") for a in Recorder.last.host.argv)
    assert Recorder.last.opened["cwd"] == GUEST_WORKSPACE
    assert (env.host_cwd, env.host_cwd_mount) == (str(workspace), GUEST_WORKSPACE)   # as Docker declares it


@pytest.mark.parametrize("session_cwd", ["/home/user", "/tmp", "/work", "relative/dir", "/no/such/dir", ""])
def test_what_is_no_host_project_mounts_nothing(stubbed, session_cwd):
    _, create = created(mount_workspace=True, session_cwd=session_cwd)
    create(cwd="/home/user", timeout=60)
    assert mounts() == [] and Recorder.last.opened["cwd"] == "/home/user"


def test_directories_that_hold_credentials_are_never_mounted(stubbed, monkeypatch):
    home = stubbed["tmp"] / "home" / "me"
    hermes = home / "elsewhere" / "hermes"
    for d in (hermes / "profiles" / "p", home / "project", stubbed["tmp"] / "home" / "me2"):
        d.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(provider_module, "_hermes_home", lambda: str(hermes))
    _, create = created(mount_workspace=True)
    for refused in ("/", home.parent, home, hermes.parent, hermes, hermes / "profiles" / "p"):
        create(cwd=str(refused), timeout=60)
        assert mounts() == [], refused
    for allowed in (home / "project", stubbed["tmp"] / "home" / "me2"):
        create(cwd=str(allowed), timeout=60)
        assert mounts() == [os.path.realpath(allowed)]


def test_a_wildcard_in_a_mounted_path_is_refused(stubbed):
    """Node reads `*` in --allow-fs-read as a prefix wildcard: it would allow the siblings too."""
    odd = stubbed["tmp"] / "proj*"
    odd.mkdir()
    _, create = created(mount_workspace=True)
    with pytest.raises(ValueError, match="confine"):
        create(cwd=str(odd), timeout=60)


def test_host_paths_map_into_the_workspace_by_whole_components():
    assert guest_path("/srv/ws", "/srv/ws") == GUEST_WORKSPACE
    assert guest_path("/srv/ws/a/b/", "/srv/ws") == f"{GUEST_WORKSPACE}/a/b"
    assert guest_path("/srv/ws-other", "/srv/ws") is None and guest_path("/srv/ws", "") is None
    assert _guest_cwd("/srv/ws/a", "/srv/ws") == f"{GUEST_WORKSPACE}/a"
    assert _guest_cwd("/home/user", "/srv/ws") == GUEST_WORKSPACE
    assert _guest_cwd("/tmp", "") == "/tmp" and _guest_cwd("/tmp/no-such-dir", "") == "/tmp/no-such-dir"
    assert _guest_cwd("/home/username", "") == "/home/user"      # not under /home/user


def test_an_unmounted_host_directory_under_tmp_is_not_a_guest_path(monkeypatch):
    monkeypatch.setattr(provider_module.os.path, "isdir", lambda path: path == "/tmp/project")
    assert _guest_cwd("/tmp/project", "") == "/home/user"


def test_a_command_given_a_host_path_starts_in_its_guest_path():
    """Hermes passes a host directory it does not recognise as one (not /Users or /home) to every
    command as its cwd."""
    backend = UnkernelBackend(lambda: None, workspace="/srv/ws")
    assert backend.prepare("ls", "/srv/ws/a b") == f"cd -- '{GUEST_WORKSPACE}/a b' || exit 1\nls"
    assert backend.prepare("ls", "/home/user") == "ls"
    assert UnkernelBackend(lambda: None).prepare("ls", "/srv/ws") == "ls"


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


def test_a_version_without_recorded_hashes_is_refused(stubbed):
    provider = make_provider(version="9.9.9")
    with pytest.raises(Exception, match="no recorded hashes"):
        provider._distro(None)
    assert provider.check_requirements({}) is False


def test_a_missing_tools_dir_fails_closed(stubbed):
    _, create = created(tools_dir=str(stubbed["tmp"] / "missing"))
    with pytest.raises(RuntimeError, match="tools_dir"):
        create(cwd="/home/user", timeout=60)


def test_a_persistent_disk_is_the_only_one_its_host_can_reach(stubbed):
    sandboxes = stubbed["tmp"] / "sandboxes"
    _, create = created(persistent_disk=True, sandbox_dir=str(sandboxes))
    create(cwd="/home/user", timeout=60, task_id="t1")
    config, argv = Recorder.last.host.config, Recorder.last.host.argv
    disk = os.path.join(os.path.realpath(sandboxes), "t1.img")
    assert config["data_disk"] == disk and "/data/user" in config["setup"]
    assert [a for a in argv if a.startswith("--allow-fs-write=")] == [f"--allow-fs-write={disk}*"]
    assert f"--allow-fs-read={os.path.realpath(sandboxes)}" not in argv
    assert os.stat(sandboxes).st_mode & 0o077 == 0
    # Node's permission model refuses fsync, which the guest's block device needs: the preload stubs
    # it in every thread, and the backend fsyncs the image itself once the guest is down.
    assert f"--import={NOFSYNC_PRELOAD}" in argv and f"--allow-fs-read={os.path.realpath(NOFSYNC_PRELOAD)}" in argv


def test_disk_names_are_safe_and_never_shared():
    assert _disk_id("t1") == "t1"
    ids = [_disk_id(t) for t in ("a:b", "a_b", "a/b", "../a", "x" * 300, "x" * 301, "", ".")]
    assert len(set(ids)) == len(ids)
    assert all("/" not in i and not i.startswith(".") and len(i) < 100 for i in ids)


def test_a_disk_in_use_is_refused_until_released(tmp_path):
    """Two kernels writing one ext4 image would corrupt it."""
    class Host:
        boot_ms = 1
        def start(self): (tmp_path / "d.img").touch()
        def alive(self): return True
        def close(self, force=False): pass

    first, second = (UnkernelBackend(Host, data_disk=str(tmp_path / "d.img")) for _ in range(2))
    first.boot()
    assert os.stat(tmp_path / "d.img").st_mode & 0o777 == 0o600
    with pytest.raises(GuestError, match="in use by another session"):
        second.boot()
    first.close()
    second.boot()
    second.close()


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
