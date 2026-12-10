"""Native Engine and T3 integration for the local workbench."""

from importlib import import_module


def supports(plan):
    return "launchd" in plan


def legacy_module(name):
    if name == "launchd":
        return import_module(f"{__name__}.{name}")
    raise AttributeError(name)
