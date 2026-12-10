"""Builder profiles shared by the console, scheduler and worker host."""

from ..models import RoleProfile, WorkerRole


def builder_routes(settings):
    additional = settings.get("builders", {})
    return {
        "default": settings["builder"],
        **{name: route for name, route in additional.items() if name != "default"},
    }


def builder_profile(route):
    return RoleProfile(
        WorkerRole.BUILDER, route["provider"], route["model"], route["effort"]
    )


def builder_route(settings, profile):
    for route in builder_routes(settings).values():
        if builder_profile(route) == profile:
            return route
    raise ValueError("selected builder profile is no longer available")
