"""Protocol tests for the guest driver, against the fake console in `fake_guest.py`.

Each test here is a regression test for a bug that was found on real hardware first:
the prompt with no trailing newline (a line reader hangs), the tty echo swallowing markers,
interactive commands eating the next command line, and an unbounded output flood.
"""

from __future__ import annotations

import time

from _helpers import make_env


def test_boots_to_prompt_without_newline(env):
    """The prompt has no trailing newline: a readline()-based driver never returns from this."""
    started = time.time()
    env.ensure_started()
    assert time.time() - started < 5


def test_prompt_banner_is_not_command_output(env):
    """The welcome line and kernel noise must not leak into the first tool result."""
    result = env.execute("FAKE:out=hello")
    assert result["output"].strip() == "hello", result
    assert "Welcome to" not in result["output"]
    assert "kwemu" not in result["output"]


def test_echo_of_the_command_line_is_not_the_result(env):
    """The console echoes the input line; the marker must survive that echo."""
    result = env.execute("FAKE:out=value-not-echo")
    assert result["output"].strip() == "value-not-echo"
    assert "__UNK" not in result["output"]


def test_exit_codes_pass_through(env):
    assert env.execute("FAKE:code=0")["exit_code"] == 0
    assert env.execute("FAKE:code=42")["exit_code"] == 42


def test_commands_get_dev_null_for_stdin(env):
    """An interactive command must not be able to eat the next command line."""
    result = env.execute("FAKE:out=ok")
    assert result["output"].strip() == "ok", "driver did not give the command /dev/null for stdin"


def test_timeout_returns_124_and_the_guest_recovers(env):
    result = env.execute("FAKE:sleep=30 FAKE:out=late", timeout=1)
    assert result["exit_code"] == 124
    assert "timeout" in result["output"]
    assert env.execute("FAKE:out=back")["output"].strip() == "back"


def test_dead_guest_is_restarted(env):
    env.execute("FAKE:die")
    result = env.execute("FAKE:out=after-restart")
    assert result["output"].strip() == "after-restart"


def test_output_flood_is_capped(env):
    result = env.execute("FAKE:flood=1200000", timeout=120)  # ~11 MB: over the 8 MiB cap
    assert "truncated" in result["output"]
    assert result["exit_code"] == 0, "a capped flood must still report the command's exit code"
    assert len(result["output"]) <= 9 * 1024 * 1024


def test_raw_bytes_do_not_crash_the_reader(env):
    result = env.execute("FAKE:raw=fffe41ff0a")
    assert result["exit_code"] == 0
    assert result["output"]


def test_cleanup_is_idempotent(env):
    env.ensure_started()
    env.cleanup()
    env.cleanup()  # must not raise: a raise would skip settling this environment's processes


def test_leading_cd_moves_the_tracked_cwd(env):
    """Hermes' file tools and later commands start where the previous `cd` left the shell."""
    env.execute("cd /etc && FAKE:out=ok")
    assert env.cwd == "/etc"
    env.execute("cd relative && FAKE:out=ok")
    assert env.cwd == "/etc/relative"


def test_failed_command_does_not_move_cwd(env):
    env.execute("cd /var")
    env.execute("cd /nope FAKE:code=1")
    assert env.cwd == "/var"


def test_explicit_cwd_argument_wins(env):
    env.execute("cd /etc")
    env.execute("pwd", cwd="/srv")
    assert env.cwd == "/srv"
