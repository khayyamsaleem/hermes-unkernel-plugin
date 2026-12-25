"""The backend under Hermes's own shell machinery (TransportShell), against the fake host.

What a session needs from a terminal backend, checked through ``ScriptBackend.open``: the login
snapshot, exported variables and the working directory carried between commands, real exit
statuses, stdin, timeouts that end the command but not the guest, background processes, and a
guest that comes back (and says so) after it dies.
"""

from __future__ import annotations

import time

import pytest

from _helpers import make_host

pytest.importorskip("terminal_backends.plugin", reason="needs Hermes and its dependencies importable")

from unkernel_backend.backend import UnkernelBackend  # noqa: E402


@pytest.fixture
def shell(tmp_path):
    backend = UnkernelBackend(lambda: make_host())
    backend.boot()
    env = backend.open(cwd=str(tmp_path), timeout=30, scratch=str(tmp_path), persistent=True)
    backend.attach(env)
    yield env, backend
    env.cleanup()


def test_exports_and_cwd_carry_between_commands(shell, tmp_path):
    env, _ = shell
    (tmp_path / "sub").mkdir()
    assert env.execute("export GREETING=hello-from-the-last-command")["returncode"] == 0
    assert env.execute("echo $GREETING")["output"].strip() == "hello-from-the-last-command"
    assert env.execute("cd sub")["returncode"] == 0
    assert env.execute("pwd")["output"].strip().endswith("/sub")
    assert env.cwd.endswith("/sub")


def test_exit_status_stdin_and_awkward_commands(shell):
    env, _ = shell
    assert env.execute("exit 3")["returncode"] == 3
    assert env.execute("(echo sub; exit 4)")["returncode"] == 4
    assert env.execute("echo kept # trailing comment")["output"].strip() == "kept"
    payload = "".join(f"line {i}\n" for i in range(20000))
    result = env.execute("awk 'END { print NR }'", stdin_data=payload)
    assert result["returncode"] == 0 and result["output"].strip() == "20000"
    long = env.execute("printf %s " + "a" * 50000 + " | wc -c")
    assert long["output"].strip() == "50000"


def test_a_timeout_ends_the_command_not_the_guest(shell):
    env, backend = shell
    started = time.time()
    result = env.execute("sleep 30; echo never", timeout=2)
    assert result["returncode"] == 124 and result.get("hermes_timed_out")
    assert time.time() - started < 10
    assert "never" not in result["output"]
    assert env.execute("echo alive")["output"].strip() == "alive"
    assert backend._boots == 1, "the guest was not rebooted"


def test_background_processes_run_and_finish(shell, tmp_path):
    from terminal_backends.process_registry import ProcessRegistry
    env, _ = shell
    registry = ProcessRegistry()
    session = registry.spawn_via_env(env, "sleep 1; echo bg-done", cwd=str(tmp_path))
    assert session.pid
    assert env.execute("echo foreground-meanwhile")["output"].strip() == "foreground-meanwhile"
    result = registry.wait(session.id, timeout=20)
    assert "bg-done" in str(result), result


def test_a_dead_guest_is_replaced_and_the_model_is_told(shell):
    env, backend = shell
    assert env.execute("true")["returncode"] == 0
    backend._host._send({"op": "crash"})
    time.sleep(0.3)
    result = env.execute("echo back")
    assert result["output"].strip().endswith("back")
    assert result.get("environment_recreated") is True
    assert backend._boots == 2


def test_cleanup_stops_the_host(tmp_path):
    backend = UnkernelBackend(lambda: make_host())
    host = backend.boot()
    env = backend.open(cwd=str(tmp_path), timeout=30, scratch=str(tmp_path), persistent=True)
    env.cleanup()
    assert host._proc.poll() is not None
    from unkernel_backend.host import GuestError
    with pytest.raises(GuestError):
        backend.boot()
