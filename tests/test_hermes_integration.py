"""Integration: Hermes's real wiring for a plugin backend, against a real unkernel guest.

`agent.terminal_env_registry` → `terminal_backends.backends._create_environment` → the environment
the terminal tool is handed → a guest booted by host.mjs under Node's permission model. No LLM in
the loop. Skipped unless `UNKERNEL_RUN_INTEGRATION=1` (it needs Node 24+ and the runtime files:
set `UNKERNEL_ASSETS_DIR` to a directory prepared with `assets.py fetch`, or let the first run
download them into `UNKERNEL_CACHE_DIR`).
"""

from __future__ import annotations

import json
import os
import socket
import time

import pytest

from _helpers import make_provider

pytestmark = pytest.mark.skipif(
    os.getenv("UNKERNEL_RUN_INTEGRATION") != "1",
    reason="set UNKERNEL_RUN_INTEGRATION=1 to boot a real guest (needs Node 24+)",
)

pytest.importorskip("terminal_backends.backends", reason="needs Hermes and its dependencies importable")


def _settings(**extra):
    settings = {"distro": "debian", "mem_mb": 768, "cpus": 1}
    if os.getenv("UNKERNEL_ASSETS_DIR"):
        settings["assets_dir"] = os.environ["UNKERNEL_ASSETS_DIR"]
    if os.getenv("UNKERNEL_CACHE_DIR"):
        settings["cache_dir"] = os.environ["UNKERNEL_CACHE_DIR"]
    settings.update(extra)
    return settings


def _register(**extra):
    from agent import terminal_env_registry as registry
    provider = make_provider(**_settings(**extra))
    registry.register_provider(provider)
    return registry, provider


@pytest.fixture
def make_env():
    made = []

    def make(cwd="/home/user", task_id="integration", **extra):
        _register(**extra)
        from terminal_backends.backends import _create_environment
        env = _create_environment(env_type="unkernel", image="", cwd=str(cwd), timeout=60, task_id=task_id)
        made.append(env)
        return env

    yield make
    for env in made:
        env.cleanup()


def test_registry_exposes_the_backend_with_its_classification():
    registry, _ = _register()
    assert "unkernel" in registry.plugin_backend_names()
    assert registry.provider_flag("unkernel", "is_container") is True
    assert registry.provider_flag("unkernel", "is_remote") is True
    assert registry.provider_flag("unkernel", "supports_streams") is False
    assert registry.provider_flag("unkernel", "skip_container_guards") is True


def test_commands_run_in_the_guest_with_the_workspace_mounted_read_only(make_env, tmp_path):
    (tmp_path / "from-host.txt").write_text("host file\n")
    env = make_env(cwd=tmp_path, mount_workspace=True)
    assert getattr(env, "_hermes_backend_name", "") == "unkernel"
    result = env.execute("uname -m; id -un; pwd; cat from-host.txt")
    assert result["returncode"] == 0, result
    assert result["output"].split() == ["aarch64", "user", "/work", "host", "file"]
    write = env.execute("echo x > /work/new.txt")
    assert write["returncode"] != 0 and not (tmp_path / "new.txt").exists()


@pytest.mark.parametrize("where", ["this-checkout", "tmp"])
def test_the_terminal_tool_starts_in_the_mounted_session_directory(where, tmp_path, monkeypatch):
    """Through Hermes's own terminal tool, not the factory. A session directory under /Users or /home
    (this checkout, usually) is swapped for the backend's default before the provider sees it; one
    elsewhere is passed to every command as a host path. Both must land in /work, read-only."""
    from terminal_backends.lifecycle import cleanup_all_environments
    from tools.terminal_tool import terminal_tool

    if where == "tmp":
        host, marker = str(tmp_path), "note.txt"
        (tmp_path / marker).write_text("hi\n")
    else:
        host, marker = os.path.dirname(os.path.abspath(__file__)), os.path.basename(__file__)
    _register(mount_workspace=True, session_cwd=host)
    monkeypatch.setenv("TERMINAL_ENV", "unkernel")
    monkeypatch.setenv("TERMINAL_CWD", host)
    task = f"integration-terminal-tool-{where}"

    def run(command, **kwargs):
        return json.loads(terminal_tool(command, task_id=task, **kwargs))

    try:
        first = run(f"pwd; ls {marker}")
        assert first["exit_code"] == 0 and first["output"].split() == ["/work", marker], first
        assert run("touch made-in-the-guest")["exit_code"] != 0
        assert not os.path.exists(os.path.join(host, "made-in-the-guest"))
        assert run("pwd", workdir=host)["output"].strip() == "/work"
        assert run("mkdir -p /home/user/sub && cd /home/user/sub")["exit_code"] == 0
        assert run("pwd")["output"].strip() == "/home/user/sub"      # a cd in the sandbox home carries
    finally:
        # Without a session key every task shares the "default" sandbox: release whatever this made.
        cleanup_all_environments()


def test_session_state_exit_codes_and_stdin(make_env):
    env = make_env()
    assert env.execute("export GREETING=carried; mkdir -p ~/proj && cd ~/proj")["returncode"] == 0
    assert env.execute("echo $GREETING; pwd")["output"].split() == ["carried", "/home/user/proj"]
    assert env.execute("(echo sub; exit 3)")["returncode"] == 3
    assert env.execute("echo kept # trailing comment")["output"].strip() == "kept"
    payload = "".join(f"line {i}\n" for i in range(50000))
    result = env.execute("awk 'END { print NR; print }'", stdin_data=payload)
    assert result["output"].split() == ["50000", "line", "49999"], result
    shipped = env.execute("umask 077 && base64 -d > /tmp/shipped", stdin_data="aGVsbG8=")
    assert shipped["returncode"] == 0
    assert env.execute("cat /tmp/shipped; echo; stat -c %a /tmp/shipped")["output"].split() == ["hello", "600"]
    assert env.execute("printf %s " + "a" * 20000 + " | wc -c")["output"].strip() == "20000"


def test_a_timeout_kills_the_command_and_keeps_the_guest(make_env):
    env = make_env()
    assert env.execute("echo before > /tmp/state")["returncode"] == 0
    started = time.time()
    result = env.execute("sleep 120; echo never", timeout=3)
    assert result["returncode"] == 124 and time.time() - started < 15, result
    assert env.execute("cat /tmp/state; pgrep -x sleep || echo no-sleep")["output"].split() == ["before", "no-sleep"]


def test_background_processes(make_env):
    from terminal_backends.process_registry import ProcessRegistry
    env = make_env()
    registry = ProcessRegistry()
    session = registry.spawn_via_env(env, "sleep 2; echo bg-done")
    assert env.execute("echo meanwhile")["output"].strip() == "meanwhile"
    assert "bg-done" in str(registry.wait(session.id, timeout=30))


def test_no_network_and_no_secrets_in_the_guest(make_env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-integration-canary")
    env = make_env()
    result = env.execute("timeout 5 bash -c 'echo > /dev/tcp/1.1.1.1/80' && echo NET-OPEN || echo blocked; "
                         "printenv | grep -c canary; grep -l canary /proc/*/environ 2>/dev/null | wc -l")
    assert result["output"].split()[-3:] == ["blocked", "0", "0"], result


def test_the_network_never_reaches_this_machines_loopback(make_env):
    """The guest's gateway can stand for the host's 127.0.0.1; the network setting must not open it."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(0.2)
        port = server.getsockname()[1]
        env = make_env(network=True)
        env.execute(f"for ip in 10.0.2.2 127.0.0.1; do timeout 5 bash -c \"echo hi > /dev/tcp/$ip/{port}\"; done")
        with pytest.raises(TimeoutError):
            server.accept()


def test_tools_dir_is_on_path_and_read_only(make_env, tmp_path):
    tools = tmp_path / "tools"
    (tools / "bin").mkdir(parents=True)
    (tools / "bin" / "hello-tool").write_text("#!/bin/sh\necho tool-ran\n")
    (tools / "bin" / "hello-tool").chmod(0o755)
    env = make_env(tools_dir=str(tools), mount_workspace=False)
    result = env.execute("hello-tool; touch /opt/tools/x 2>/dev/null && echo WRITABLE || echo read-only")
    assert result["output"].split() == ["tool-ran", "read-only"], result


def test_persistent_disk_is_created_under_node_permissions_and_survives(make_env, tmp_path):
    # Node's permission model refuses fsync, which the SDK calls when it first creates a data disk.
    disks = tmp_path / "disks"
    env = make_env(task_id="disk", persistent_disk=True, sandbox_dir=str(disks))
    assert env.execute("echo kept > /data/user/f && cat /data/user/f")["output"].strip() == "kept"
    env.cleanup()
    again = make_env(task_id="disk", persistent_disk=True, sandbox_dir=str(disks))
    assert again.execute("cat /data/user/f")["output"].strip() == "kept"


def test_commands_longer_than_a_spawn_frame_run(make_env):
    # unkernel's spawn frame holds 64 KiB; Hermes wraps a command in its own script, and a model
    # writing a file with a heredoc easily passes that.
    env = make_env(task_id="long")
    for size in (60_000, 300_000):
        result = env.execute("cat <<'EOF' | wc -c\n" + "b" * size + "\nEOF")
        assert result["returncode"] == 0 and result["output"].strip() == str(size + 1), (size, result)
    assert env.execute("ls -a /tmp | grep -c hermes-script || true")["output"].strip() == "0"
    # A staged script still gets the command's stdin.
    result = env.execute("head -c 10; echo; echo " + "c" * 70_000 + " | wc -c", stdin_data="from-stdin and more")
    assert result["output"].split() == ["from-stdin", "70001"], result
