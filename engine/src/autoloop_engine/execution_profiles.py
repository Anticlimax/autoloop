"""Identity of the local runner that performs registered assertions."""

from .models import RoleProfile, WorkerRole

REGISTERED_CHECKS = RoleProfile(
    WorkerRole.BUILDER, "local", "registered-checks", "none"
)
HOST_VERIFICATION_PROFILE = {"provider": "host", "model": "项目验收", "effort": ""}
