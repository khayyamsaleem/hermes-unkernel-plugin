#!/usr/bin/env python3
"""Verify the backend through Hermes' own wiring, using Hermes' own interpreter.

    PY=$(ls -d ~/.hermes/installs/*/environments/*/venv/bin/python3 | head -1)
    "$PY" tests/verify_backend.py          # or simply: ./bench/e2e.sh

Lives in `tests/` on purpose: `hermes plugins validate` audits every `.py` under the plugin root
except `tests/`, `docs/` and dot-dirs, and this script deliberately registers the provider the way
the plugin host does so it can prove *where* the registration lands and that Hermes' own factory
builds this backend. It is a test harness, not plugin code.

Checks, in order:
  1. the provider registers in the real `agent.terminal_env_registry` under `unkernel`
  2. the classification flags core consults (is_container / is_remote / supports_streams /
     skip_container_guards) come back correctly
  3. `tools.terminal_tool_backends._create_environment("unkernel", …)` — the exact factory the
     terminal tool calls — builds our environment, stamps `_hermes_backend_name`, and maps the
     cwd core passes onto `/work`
  4. a command runs in the guest: aarch64, uid 1000 `user`, the host workspace readable read-only

Exit code is 0 only if every check passes. This is the deterministic end-to-end: no LLM, no model
provider, no config mutation.
"""
from __future__ import annotations

import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "bench"))   # _bootstrap

import _bootstrap  # noqa: E402

_bootstrap.load()

from unkernel_backend.provider import UnkernelProvider  # noqa: E402
from unkernel_backend.unkernel_env import GUEST_WORKSPACE  # noqa: E402

failures: list[str] = []


def check(label: str, ok: bool, detail: object = "") -> None:
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{': ' + str(detail) if detail else ''}", flush=True)
    if not ok:
        failures.append(label)


def main() -> int:
    from agent import terminal_env_registry as registry

    registry.register_provider(UnkernelProvider())
    check("backend registered as 'unkernel'", "unkernel" in registry.plugin_backend_names(),
          ", ".join(registry.plugin_backend_names()) or "(none)")
    check("is_container (container path semantics)", registry.provider_flag("unkernel", "is_container") is True)
    check("is_remote (host hints suppressed)", registry.provider_flag("unkernel", "is_remote") is True)
    check("supports_streams off (no exec_prefix)", registry.provider_flag("unkernel", "supports_streams") is False)
    check("skip_container_guards on for a read-only mount",
          registry.provider_flag("unkernel", "skip_container_guards") is True)

    from tools import terminal_tool_backends as backends   # needs Hermes' dependency set

    with tempfile.TemporaryDirectory() as workspace:
        with open(os.path.join(workspace, "from-host.txt"), "w") as fh:
            fh.write("host file\n")
        env = backends._create_environment(env_type="unkernel", image="", cwd=workspace,
                                           timeout=120, task_id="verify")
        try:
            check("factory stamps the backend name",
                  getattr(env, "_hermes_backend_name", "") == "unkernel")
            check("host filesystem fast path is off", env.uses_host_filesystem is False)
            result = env.execute("uname -m; id -un; head -1 /etc/os-release; pwd; cat from-host.txt")
            out = result["output"]
            check("command reaches the guest", result["exit_code"] == 0, f"exit={result['exit_code']}")
            check("guest architecture is aarch64", "aarch64" in out, out.splitlines()[:1])
            check("guest user is uid-1000 'user'", "user" in out)
            check("cwd mapped onto the read-only mount", GUEST_WORKSPACE in out)
            check("host workspace readable at /work", "host file" in out)
            check("no command echo in the result", "uname -m" not in out)
        finally:
            env.cleanup()

    print()
    if failures:
        print(f"FAILED: {len(failures)} check(s): {', '.join(failures)}")
        return 1
    print("verified: Hermes' wiring path builds this backend and runs commands in the guest")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
