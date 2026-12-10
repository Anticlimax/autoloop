"""Shared task board lanes and their persisted scheduler state."""

from ..models import TaskState

TASK_LANES = {
    None: (TaskState.BACKLOG, None, {}),
    "run_queue": (TaskState.TODO, None, {}),
    "external_wait": (TaskState.BLOCKED, "human", {"manual_gate": True}),
    "roadmap": (TaskState.BACKLOG, None, {"deferred_scope": True}),
}


def apply_lane(policy, lane):
    state, archetype, flags = TASK_LANES[lane]
    policy.pop("manual_gate", None)
    policy.pop("deferred_scope", None)
    policy.update(lane=lane, **flags)
    return state, archetype
