"""GuestHost and GuestProcess against the fake host: the handle Hermes's wait loop drives."""

from __future__ import annotations

import os
import time

import pytest

from _helpers import make_host
from unkernel_backend import host as host_module
from unkernel_backend.host import FAILED_TO_START, LOST, GuestError


def read_all(proc, timeout=20.0) -> bytes:
    """Drain stdout to EOF the way a reader would, then return what was printed."""
    data, deadline = b"", time.time() + timeout
    while time.time() < deadline:
        chunk = proc.stdout.read(65536)
        if not chunk:
            return data
        data += chunk
    raise AssertionError("stdout never reached EOF")


def test_exit_status_and_merged_output(host):
    proc = host.spawn(["bash", "-c", "echo out; echo err >&2; exit 3"])
    assert read_all(proc) == b"out\nerr\n"
    assert proc.wait(10) == 3
    assert proc.poll() == 3 and proc.returncode == 3


def test_stdin_is_delivered_whole_then_eof(host):
    payload = "".join(f"line {i}\n" for i in range(50000))   # ~600 KB, one request
    proc = host.spawn(["bash", "-c", "awk 'END { print NR; print }'"], stdin=payload)
    assert read_all(proc).split() == [b"50000", b"line", b"49999"]
    assert proc.wait(10) == 0
    no_stdin = host.spawn(["bash", "-c", "cat; echo eof"])   # no stdin: EOF at once, no hang
    assert read_all(no_stdin) == b"eof\n"


def hermes_drain(proc, timeout=30.0) -> bytes:
    """Hermes's drain loop: select on stdout, and stop ~300 ms after poll() reports an exit with
    the pipe idle, EOF or not (terminal_backends.environment_output._drain_fd_select)."""
    import select
    data, deadline, exited_at = b"", time.time() + timeout, None
    fd = proc.stdout.fileno()
    while time.time() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.1)
        if ready:
            chunk = os.read(fd, 4096)
            if not chunk:
                return data
            data += chunk
            continue
        if proc.poll() is not None:
            exited_at = exited_at or time.time()
            if time.time() - exited_at > 0.3:
                return data
    raise AssertionError("drain did not finish")


def test_exit_is_reported_only_after_all_output(host):
    """Hermes stops draining shortly after poll() says exited: the tail must already be in the pipe."""
    proc = host.spawn(["bash", "-c", "head -c 3000000 /dev/zero | tr '\\0' x; echo END"])
    data = hermes_drain(proc)
    assert data.endswith(b"END\n") and len(data) == 3000004
    assert proc.wait(5) == 0


def test_a_slow_reader_pauses_the_program_instead_of_buffering_everything(host, monkeypatch):
    monkeypatch.setattr(host_module, "HIGH_WATER", 64 * 1024)
    monkeypatch.setattr(host_module, "LOW_WATER", 16 * 1024)
    sent = []
    original = host._send
    host._send = lambda message: (sent.append(message.get("op")), original(message))[1]
    proc = host.spawn(["bash", "-c", "head -c 4000000 /dev/zero"])
    time.sleep(1.0)              # nobody reads: the pipe fills, the queue passes HIGH_WATER
    assert "pause" in sent
    assert proc._queued < 4_000_000
    assert len(read_all(proc)) == 4_000_000
    assert "resume" in sent and proc.wait(10) == 0


def test_concurrent_programs_get_their_own_output(host):
    slow = host.spawn(["bash", "-c", "sleep 0.5; echo slow"])
    quick = host.spawn(["bash", "-c", "echo quick"])
    assert read_all(quick) == b"quick\n" and quick.wait(5) == 0
    assert slow.poll() is None
    assert read_all(slow) == b"slow\n" and slow.wait(5) == 0


def test_kill_ends_the_program_and_the_guest_stays_up(host):
    proc = host.spawn(["bash", "-c", "sleep 60; echo never"])
    time.sleep(0.2)
    started = time.time()
    proc.kill()
    assert proc.wait(5) == 128 + 9
    assert time.time() - started < 3
    assert read_all(proc) == b""
    assert host.alive()
    after = host.spawn(["bash", "-c", "echo still here"])
    assert read_all(after) == b"still here\n"


def test_a_handle_has_no_pid():
    """Hermes kills proc.pid's process tree on this host when a wait wedges: a guest pid must not be there."""
    guest = make_host()
    guest.start()
    try:
        proc = guest.spawn(["true"])
        assert not hasattr(proc, "pid")
        proc.wait(5)
    finally:
        guest.close()


def test_wait_times_out_like_popen(host):
    import subprocess
    proc = host.spawn(["bash", "-c", "sleep 5"])
    with pytest.raises(subprocess.TimeoutExpired):
        proc.wait(0.2)
    proc.kill()
    proc.wait(5)


def test_spawn_failure_is_an_exit_status_not_an_exception(host):
    proc = host.spawn(["/no/such/program"])
    assert proc.wait(5) == FAILED_TO_START
    assert b"unkernel:" in read_all(proc)


def test_boot_error_is_raised_with_the_reason():
    guest = make_host(fail_boot="no kernel today")
    with pytest.raises(GuestError, match="no kernel today"):
        guest.start()
    assert not guest.alive()


def test_ready_timeout_kills_the_host():
    guest = make_host(ready_timeout=0.5, never_ready=True)
    with pytest.raises(GuestError, match="did not come up"):
        guest.start()
    assert guest._proc.poll() is not None


def test_host_death_ends_running_programs_and_later_spawns_fail_fast(host):
    running = host.spawn(["bash", "-c", "sleep 30"])
    time.sleep(0.2)
    host._send({"op": "crash"})
    assert running.wait(5) == LOST
    assert b"fresh guest" in read_all(running)
    assert not host.alive()
    late = host.spawn(["bash", "-c", "echo hi"])
    assert late.wait(5) == LOST


def test_closing_hermes_end_of_the_pipe_does_not_stall_the_guest(host):
    proc = host.spawn(["bash", "-c", "head -c 3000000 /dev/zero; echo done"])
    proc.stdout.close()          # Hermes closes stdout after its wait; output may still be coming
    assert proc.wait(10) == 0


def test_child_env_carries_no_secrets():
    env = host_module.child_env({"PATH": "/bin", "HOME": "/h", "OPENAI_API_KEY": "x",
                                 "DISCORD_BOT_TOKEN": "y", "NPM_TOKEN": "z", "LANG": "C"})
    assert env == {"PATH": "/bin", "HOME": "/h", "LANG": "C"}


def test_close_powers_off_and_is_idempotent():
    guest = make_host()
    guest.start()
    pid = guest._proc.pid
    guest.close()
    guest.close()
    assert guest._proc.poll() is not None
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
