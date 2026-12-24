"""unkernel backend package.

The real code lives here rather than at the repository root for two reasons: this directory is a
valid Python package name (the repository directory is not — it is `hermes-unkernel-plugin`), and
a prefixed name cannot shadow another plugin's modules when plugin directories share `sys.path`.
The root ``__init__.py`` is the directory-install shim Hermes loads.
"""

from __future__ import annotations

import logging
from pathlib import Path

from .provider import BACKEND_NAME, DEFAULT_VERSION, UnkernelProvider
from .sdk_env import UnkernelSdkEnvironment
from .unkernel_env import DEFAULT_GUEST_HOME, GUEST_WORKSPACE, UnkernelEnvironment

logger = logging.getLogger(__name__)

__all__ = [
    "BACKEND_NAME",
    "DEFAULT_GUEST_HOME",
    "DEFAULT_VERSION",
    "GUEST_WORKSPACE",
    "UnkernelEnvironment",
    "UnkernelProvider",
    "UnkernelSdkEnvironment",
    "register",
]


def register(ctx) -> None:
    """Register the terminal backend and the skills this plugin bundles."""
    get_config = getattr(ctx, "get_config", None)
    set_config = getattr(ctx, "set_config", None)
    provider = UnkernelProvider(get_config=get_config, set_config=set_config)
    ctx.register_terminal_environment_provider(provider)
    logger.info("unkernel: terminal backend registered (terminal.backend: unkernel)")

    skills_dir = Path(__file__).parent.parent / "skills"
    if not skills_dir.is_dir():
        return
    register_skill = getattr(ctx, "register_skill", None)
    if register_skill is None:
        logger.info("unkernel: this Hermes build has no ctx.register_skill; bundled skills skipped")
        return
    for child in sorted(skills_dir.iterdir()):
        skill_md = child / "SKILL.md"
        if child.is_dir() and skill_md.exists():
            register_skill(child.name, skill_md)
            logger.info("unkernel: bundled skill 'unkernel:%s'", child.name)
