"""Adapters for configured release hosts."""

from ..contracts import ReleaseHost
from . import t3
from .commands import CommandReleaseHost
from .t3 import retention as retention_host

__all__ = ["release_host", "retention_host"]

_COMMAND_HOST = CommandReleaseHost()


def release_host(plan: dict) -> ReleaseHost:
    if t3.supports(plan):
        from .t3.adapter import NATIVE_HOST

        return NATIVE_HOST
    return _COMMAND_HOST
