"""Hermetic tests for the Node SDK bridge environment (vm.exec, vm.spawn, egress policy)."""

from __future__ import annotations

import json
import os
import sys

import pytest

from _helpers import TESTS_DIR
from unkernel_backend.provider import UnkernelProvider
from unkernel_backend.sdk_env import UnkernelSdkEnvironment

FAKE_BRIDGE = os.path.join(TESTS_DIR, "fake_sdk_bridge.py")


def _make_sdk_env(**overrides) -> UnkernelSdkEnvironment:
    settings = dict(
        bridge_argv=[sys.executable, FAKE_BRIDGE],
        cwd="/home/user",
        timeout=10,
        task_id="sdk-test",
        distro="alpine",
        mem_mb=512,
        cpus=2,
        network=False,
        allow_host_loopback=False,
        allow_private_net=False,
        allowed_hosts="",
        mount_workspace=False,
        workspace_writable=False,
        persistent_disk=False,
        workspace="/tmp",
        sandbox_dir="/tmp/unkernel-sdk-test",
    )
    settings.update(overrides)
    return UnkernelSdkEnvironment(**settings)


def test_sdk_exec_and_cwd_tracking():
    env = _make_sdk_env()
    try:
        assert env.execute("hello") == {"output": "ran:hello", "exit_code": 0}
        assert env.execute("EXIT:42") == {"output": "rc=42", "exit_code": 42}
        env.execute("cd /etc && true")
        assert env.cwd == "/etc"
        assert env.execute("SHOW_CWD")["output"] == "/etc"
    finally:
        env.cleanup()


def test_sdk_boot_payload_carries_egress_policy(tmp_path):
    env = _make_sdk_env(
        network=True,
        allow_host_loopback=False,
        allow_private_net=False,
        allowed_hosts="dl-cdn.alpinelinux.org,*.debian.org",
        persistent_disk=True,
        sandbox_dir=str(tmp_path),
    )
    try:
        cfg = json.loads(env.execute("SHOW_BOOT")["output"])
        assert cfg["network"] is True
        assert cfg["allow_host_loopback"] is False
        assert cfg["allow_private_net"] is False
        assert cfg["allowed_hosts"] == "dl-cdn.alpinelinux.org,*.debian.org"
        assert cfg["data_path"] == os.path.join(str(tmp_path), "sdk-test.img")
    finally:
        env.cleanup()


def test_sdk_long_lived_process_pipes_and_stop():
    env = _make_sdk_env()
    try:
        stream = env.start_process("worker", ["/bin/cat"])
        assert stream.stdout.readline() == b"ready\n"
        assert env.attach_process("worker") is not None

        with pytest.raises(ValueError, match="already running"):
            env.start_process("worker", ["/bin/cat"])

        stream.stdin.write(b"ping\n")
        stream.stdin.flush()
        assert stream.stdout.readline() == b"echo:ping\n"
        assert stream.poll() is None

        assert env.stop_process("worker") is True
        assert env.attach_process("worker") is None
        assert env.stop_process("worker") is False
    finally:
        env.cleanup()


def test_sdk_bridge_recovery_after_crash():
    env = _make_sdk_env()
    try:
        dead = env.execute("DIE")
        assert dead["exit_code"] == 137
        assert env.execute("after-restart") == {"output": "ran:after-restart", "exit_code": 0}
    finally:
        env.cleanup()


def test_sdk_skip_container_guards_respects_loopback_policy():
    def make(**cfg):
        return UnkernelProvider(get_config=lambda key, default=None, _c=cfg: _c.get(key, default))

    # Under driver: sdk with allow_host_loopback: false, network: true cannot reach host 127.0.0.1.
    assert make(driver="sdk", network=True, allow_host_loopback=False).skip_container_guards is True
    assert make(driver="sdk", network=True, allow_host_loopback=True).skip_container_guards is False
    # Under driver: cli, network: true always enables host loopback, so approvals stay on.
    assert make(driver="cli", network=True).skip_container_guards is False
    # Writable mount always keeps approvals on.
    assert make(driver="sdk", mount_workspace=True, workspace_writable=True).skip_container_guards is False
