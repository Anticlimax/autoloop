"""Group pending decisions while keeping every underlying gate addressable."""

from .anti_noise import HUMAN_DECISIONS, WaitingState


def related(left, right):
    return (
        left["card"]["project_id"] == right["card"]["project_id"]
        and left["approver"] == right["approver"]
        and (
            (left["parent"] is not None and left["parent"] == right["parent"])
            or bool(left["topics"] & right["topics"])
        )
    )


def groups(entries):
    """Yield connected groups in queue order, leaving status and other gates alone."""
    pending = [
        index
        for index, entry in enumerate(entries)
        if not entry["card"].get("business_choice")
        and entry["card"].get("gate_type") in HUMAN_DECISIONS
        and entry["card"]["waiting_state"] == WaitingState.HUMAN
    ]
    assigned = set()
    for index, entry in enumerate(entries):
        if index in assigned:
            continue
        if index not in pending:
            yield [entry["card"]]
            continue
        component = [index]
        assigned.add(index)
        for member in component:
            for peer in pending:
                if peer not in assigned and related(entries[member], entries[peer]):
                    component.append(peer)
                    assigned.add(peer)
        yield [entries[member]["card"] for member in sorted(component)]


def card_for(members):
    if len(members) == 1:
        return members[0]
    first = members[0]
    return {
        "project_id": first["project_id"],
        "title": first["title"],
        "waiting_state": WaitingState.HUMAN,
        "priority": min(card["priority"] for card in members),
        "business_context": first["business_context"],
        "why_you_now": "同一议题有多项待决定，请查看各项的介入原因。",
        "options_and_default": {
            "A": "逐项按各自选项决定。",
            "B": "暂缓本议题的全部决策。",
            "default": "A",
        },
        "members": members,
    }
