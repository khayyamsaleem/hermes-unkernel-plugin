"""Integration: Hermes' real wiring path for a plugin backend, with no LLM in the loop.

`agent.terminal_env_registry.register` → `tools.terminal_tool_backends._create_environment` →
the environment object the terminal tool would be handed → a real unkernel guest.

This is the deterministic version of an end-to-end check: it proves the backend is registered under
the right name, that the factory builds *our* environment and stamps it, that classification flags
reach core, and that a command really runs in the guest. Skipped unless `UNKERNEL_RUN_INTEGRATION=1`
(it boots a guest and needs `npx`/`unkernel`).
"""

from __future__ import annotations

import os

import pytest

from _helpers import make_provider

pytestmark = pytest.mark.skipif(
    os.getenv("UNKERNEL_RUN_INTEGRATION") != "1",
    reason="set UNKERNEL_RUN_INTEGRATION=1 to boot a real guest (needs npx or unkernel on PATH)",
)


def _register():
    from agent import terminal_env_registry as registry
    provider = make_provider()
    registry.register_provider(provider)   # ProviderRegistry.export binds it under this name
    return registry, provider


def test_registry_exposes_the_backend_with_its_classification():
    registry, _ = _register()
    assert "unkernel" in registry.plugin_backend_names()
    # Core consults these through the registry, so a wrong flag changes approvals and path handling.
    assert registry.provider_flag("unkernel", "is_container") is True
    assert registry.provider_flag("unkernel", "is_remote") is True
    assert registry.provider_flag("unkernel", "supports_streams") is False
    assert registry.provider_flag("unkernel", "skip_container_guards") is True


def test_factory_builds_our_environment_and_commands_reach_the_guest(tmp_path):
    """cwd=tmp_path is the workspace core would pass; it must appear inside the guest as /work."""
    registry, _ = _register()
    # tools.terminal_tool_backends imports the config layer, which needs Hermes' own dependency set
    # (ruamel.yaml, ...). Run this one with the Hermes environment interpreter:
    #   tests/verify_backend.py uses the same path and is the canonical check.
    pytest.importorskip("hermes_yaml",
                        reason="Hermes' dependency set is not importable in this interpreter; "
                               "run tests/verify_backend.py with the Hermes environment python")
    from tools import terminal_tool_backends as backends
    from unkernel_backend.unkernel_env import GUEST_WORKSPACE

    (tmp_path / "from-host.txt").write_text("host file\n")
    env = backends._create_environment(env_type="unkernel", image="", cwd=str(tmp_path),
                                      timeout=120, task_id="integration")
    try:
        assert getattr(env, "_hermes_backend_name", "") == "unkernel", "the factory stamps the name"
        assert env.uses_host_filesystem is False
        result = env.execute("uname -m; id -un; head -1 /etc/os-release; pwd; cat from-host.txt")
        assert result["exit_code"] == 0
        output = result["output"]
        assert "aarch64" in output, output          # the guest's architecture, not this host's
        assert "user" in output
        assert "pwd" not in output.splitlines()[0]  # no echo leakage
        assert GUEST_WORKSPACE in output            # cwd was mapped onto the read-only mount
        assert "host file" in output                # and the mount is readable
    finally:
        env.cleanup()


def test_stdin_data_and_awkward_commands_reach_a_real_guest():
    """What execute_code relies on: stdin_data delivered as stdin, and commands starting with `(` or
    ending in a comment parsed as written."""
    from unkernel_backend.unkernel_env import STDIN_CHUNK
    _, provider = _register()
    env = provider.create_environment(cwd="/home/user", timeout=120, task_id="integration-stdin")
    try:
        payload = "".join(f"line {i}\n" for i in range(STDIN_CHUNK // 4))   # several chunks
        result = env.execute("wc -l; tail -1", stdin_data=payload)
        assert result["returncode"] == 0, result
        assert result["output"].split()[0] == str(STDIN_CHUNK // 4), result["output"]
        assert result["output"].rstrip().endswith(f"line {STDIN_CHUNK // 4 - 1}"), result["output"]

        shipped = env.execute("umask 077 && base64 -d > /tmp/shipped", stdin_data="aGVsbG8=")
        assert shipped["returncode"] == 0, shipped
        assert env.execute("cat /tmp/shipped; echo; stat -c %a /tmp/shipped")["output"].split() == ["hello", "600"]
        assert env.execute("ls /tmp/.unk_stdin_* 2>/dev/null | wc -l")["output"].strip() == "0", \
            "staged files are removed"

        long = env.execute("printf %s " + "a" * 5000 + " | wc -c")   # far past one console line
        assert long["returncode"] == 0 and long["output"].strip() == "5000", long

        assert env.execute("(echo sub; exit 3)")["returncode"] == 3
        assert env.execute("echo kept # trailing comment")["output"].strip() == "kept"
    finally:
        env.cleanup()
