"""Protocol tests for the guest driver, against the fake console in `fake_guest.py`.

Each test here is a regression test for a bug that was found on real hardware first:
the prompt with no trailing newline (a line reader hangs), the tty echo swallowing markers,
interactive commands eating the next command line, and an unbounded output flood.
"""

from __future__ import annotations

import time

from _helpers import make_env
from unkernel_backend import unkernel_env as env_module
from unkernel_backend.unkernel_env import child_env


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


def test_child_env_is_minimal_and_drops_secrets():
    """The Node/npx child gets only PATH/HOME/locale/cache/proxy vars, never Hermes's secrets."""
    source = {
        "PATH": "/usr/local/bin:/usr/bin",
        "HOME": "/Users/tester",
        "TMPDIR": "/tmp",
        "LANG": "en_US.UTF-8",
        "HTTPS_PROXY": "http://proxy.local:8080",
        "NO_PROXY": "localhost",
        "NPM_CONFIG_CACHE": "/tmp/npm-cache",
        "npm_config_cache": "/tmp/npm-cache",
        "UNKERNEL_CACHE_DIR": "/tmp/unkernel-cache",
        # Must never leak to the child process:
        "OPENAI_API_KEY": "sk-secret",
        "ANTHROPIC_API_KEY": "sk-ant-secret",
        "GH_TOKEN": "ghp_secret",
        "NPM_TOKEN": "npm_secret",
        "NODE_AUTH_TOKEN": "node_secret",
        "npm_config__authToken": "npm_cfg_secret",
        "AWS_SECRET_ACCESS_KEY": "aws_secret",
    }
    filtered = child_env(source)
    for keep in ("PATH", "HOME", "TMPDIR", "LANG", "HTTPS_PROXY", "NO_PROXY",
                 "NPM_CONFIG_CACHE", "npm_config_cache", "UNKERNEL_CACHE_DIR"):
        assert filtered[keep] == source[keep]
    for drop in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GH_TOKEN", "NPM_TOKEN",
                 "NODE_AUTH_TOKEN", "npm_config__authToken", "AWS_SECRET_ACCESS_KEY"):
        assert drop not in filtered


def test_ensure_started_passes_minimal_env_to_popen(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-leak")
    monkeypatch.setenv("NPM_TOKEN", "npm-must-not-leak")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.local:8080")

    captured = {}

    class _StopLaunch(RuntimeError):
        pass

    def fake_popen(argv, **kwargs):
        captured["env"] = kwargs.get("env")
        raise _StopLaunch()

    monkeypatch.setattr(env_module.subprocess, "Popen", fake_popen)
    env = make_env()
    try:
        env.ensure_started()
    except _StopLaunch:
        pass

    assert isinstance(captured.get("env"), dict)
    assert "PATH" in captured["env"]
    assert captured["env"].get("HTTPS_PROXY") == "http://proxy.local:8080"
    assert "OPENAI_API_KEY" not in captured["env"]
    assert "NPM_TOKEN" not in captured["env"]


def test_boot_links_tools_bin_onto_path(monkeypatch):
    """With tools_dir set, boot waits for /opt/tools/bin and links each entry into ~/.local/bin."""
    env = make_env(tools_dir="/tmp/tools")
    sent = []
    real_run = env._run

    def recording_run(command, *args, **kwargs):
        sent.append(command)
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(env, "_run", recording_run)
    try:
        env.ensure_started()
    finally:
        env.cleanup()
    link = [c for c in sent if "ln -sf" in c]
    assert len(link) == 1, sent
    assert "/opt/tools/bin" in link[0] and "~/.local/bin" in link[0]


def test_boot_without_tools_dir_links_nothing(monkeypatch):
    env = make_env()
    sent = []
    real_run = env._run
    monkeypatch.setattr(env, "_run", lambda c, *a, **k: (sent.append(c), real_run(c, *a, **k))[1])
    try:
        env.ensure_started()
    finally:
        env.cleanup()
    assert not any("ln -sf" in c for c in sent)


def test_results_carry_returncode_for_hermes_core(env):
    """Core reads ``returncode``: without it the terminal tool reported every command as exit 0 and
    execute_code's checked setup steps (mkdir of its sandbox dir) all failed."""
    ok = env.execute("echo FAKE:code=0")
    bad = env.execute("echo FAKE:code=3")
    assert ok["returncode"] == ok["exit_code"] == 0
    assert bad["returncode"] == bad["exit_code"] == 3


def _record(monkeypatch, env):
    sent = []
    real_run = env._run

    def recording_run(command, *args, **kwargs):
        sent.append((command, kwargs.get("stdin_path")))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(env, "_run", recording_run)
    return sent


def test_stdin_data_is_staged_in_short_chunks_and_becomes_stdin(env, monkeypatch):
    """Hermes ships files as `base64 -d > path` with the payload in stdin_data (execute_code's
    script and every RPC reply). A tty console cannot pipe it, so it is staged in a guest file."""
    env.ensure_started()
    sent = _record(monkeypatch, env)
    payload = "x" * (env_module.STDIN_CHUNK * 2)          # base64 makes it 4/3 longer: 3 chunks
    result = env.execute("echo FAKE:out=done", stdin_data=payload)
    assert result["returncode"] == 0 and "done" in result["output"]
    chunks = [c for c, _ in sent if c.startswith("printf %s")]
    assert len(chunks) == 3, sent
    assert all(len(c) < 4096 for c, _ in sent), "every console line stays short"
    final_command, stdin_path = sent[-1]
    assert final_command == "echo FAKE:out=done"
    assert stdin_path and stdin_path.startswith("/tmp/.unk_stdin_")
    assert any(c.startswith("umask 077; base64 -d") for c, _ in sent), "staged owner-only"


def test_commands_run_through_eval_of_one_quoted_word(env, monkeypatch):
    """Pasted raw into `(...)`, a command starting with `(` became `((` (bash arithmetic)."""
    env.ensure_started()
    lines = []
    real_write = env._proc.stdin.write
    monkeypatch.setattr(env._proc.stdin, "write", lambda data: (lines.append(data), real_write(data))[1],
                        raising=False)
    env.execute("(echo FAKE:out=sub) # a trailing comment")
    sent = b"".join(lines).decode()
    assert "(eval '(echo FAKE:out=sub) # a trailing comment')" in sent, sent


def test_a_command_too_long_for_one_console_line_is_staged_and_sourced(env, monkeypatch):
    env.ensure_started()
    lines = []
    real_write = env._proc.stdin.write
    monkeypatch.setattr(env._proc.stdin, "write", lambda data: (lines.append(data), real_write(data))[1],
                        raising=False)
    long_command = "echo FAKE:out=long; : " + "a" * (env_module.MAX_CONSOLE_LINE * 2)
    result = env.execute(long_command)
    assert result["returncode"] == 0, result
    assert all(len(line) <= env_module.MAX_CONSOLE_LINE for line in lines), "no line over the limit"
    assert ". /tmp/.unk_stdin_" in lines[-1].decode(), "the last line sources the staged command"


def test_concurrent_callers_each_get_their_own_result(env):
    """execute_code's remote kernel polls two things from two threads on one environment.

    A slow command and a quick one sent while it runs: the console answers both back to back, so
    without serialization one caller's _take() swallows the other's end marker and it times out.
    """
    import threading

    env.ensure_started()
    for round_ in range(5):
        results = {}

        def call(name, command, timeout):
            results[name] = env.execute(command, timeout=timeout)

        slow = threading.Thread(target=call, args=("slow", "echo FAKE:out=slow FAKE:sleep=0.3", 10))
        slow.start()
        time.sleep(0.1)
        quick = threading.Thread(target=call, args=("quick", "echo FAKE:out=quick", 3))
        quick.start()
        slow.join(15)
        quick.join(15)
        for name in ("slow", "quick"):
            assert results[name]["returncode"] == 0, (round_, name, results[name])
            assert results[name]["output"].strip() == name, (round_, name, results[name])
