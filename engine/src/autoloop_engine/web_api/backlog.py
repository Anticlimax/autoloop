"""Create visible, unscheduled project cards atomically from a conversation."""

import hashlib
import json
import re
from pathlib import PurePosixPath

from ..daemon.api import scan_input
from ..db.ledger import ApprovalDenied, VersionConflict
from ..db.task_numbers import allocate_task_numbers
from ..human_brief import generate_brief, validate_brief
from ..memory.signals import FrictionKind, record_friction
from ..planner.delivery_contract import (
    LATEST_PANEL_REQUEST,
    PROFILE_NAME,
    normalize_delivery_intent,
    original_submission,
    validate_input,
)
from ..planner.replan import (
    _check_dependencies,
    _link,
    allow_derivation,
    derivation_limit,
)
from ..planner.target_availability import declared_target, task_availability, validate_target
from ..planner.validator import Criterion, criterion_executable
from ..planner.write_scope import described_write_scope, write_paths
from ..review_policy._scope import out_of_scope
from ..routing.task_type import classify
from .graph import FOCUS, TASK_LANES, _group, project_tasks, resolve_task, task_lane, validate_run_queue
from .task_edits import schedule_human_briefs
from .viewmodels import business_text, public_key
from .workspace_evidence import validate_observations

class ApprovedPlanSuperseded(ValueError):
    pass


def _approved_request(db, origin):
    approved = db.execute(f"""
        SELECT request.id, revision.spec_version
        FROM tasks root JOIN tasks request ON request.id=({LATEST_PANEL_REQUEST})
        JOIN task_revisions revision ON revision.task_id=root.id
          AND json_extract(revision.diff_json,'$.receipt.task_id')=request.id
        WHERE root.id=? AND root.source_type='panel_requirement' AND root.project_id=?
          AND root.client_scope=?
    """, (origin["source_ref"], origin["project_id"], origin["client_scope"])).fetchone()
    if not approved:
        raise ValueError("补正须关联已批准的需求任务")
    if approved["id"] not in (origin["id"], origin["parent_task_id"]):
        raise ApprovedPlanSuperseded(
            f"原任务所属计划已被替代，请选择当前批准版（第 {approved['spec_version']} 版）的任务"
        )
    return approved["id"]


def _signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _same_submission(card, signature, row, existing):
    if row["signature"] == signature:
        return True
    if not row["origin"] or "correction_of" not in card:
        return False
    try:
        origin = resolve_task(existing, card["correction_of"])
    except ValueError:
        return False
    if origin["id"] != row["origin"]:
        return False
    return any(row["signature"] == _signature({**card, "correction_of": ref}) for ref in (
        public_key(origin["id"]), origin["task_number"],
    ) if ref)


def _correction_fingerprint(db, origin, policy, card, ids, existing):
    job = policy.get("workspace_run") or {}
    if job:
        run = (job.get("thread"), job.get("key"), job.get("run"))
        candidate = job.get("head") or (job.get("handoff") or {}).get("candidate")
    else:
        native = db.execute("""SELECT id,head_commit FROM runs
            WHERE task_id=? AND spec_version=? AND is_drill=0 AND role IN ('builder','fix')
            ORDER BY fencing_epoch DESC,rowid DESC LIMIT 1""",
            (origin["id"], origin["spec_version"]),
        ).fetchone()
        run, candidate = native if native else (None, None)
    if not candidate:
        candidate = (task_availability(db, origin, policy) or {}).get("candidate")
    content = {field: value for field, value in card.items() if field not in ("key", "correction_of")}
    if "after" in content:
        content["after"] = [ids[key] for key in card["after"]]
    if "requires" in content:
        content["requires"] = [
            {**edge, "task": resolve_task(existing, edge["task"])["id"]} for edge in card["requires"]
        ]
    return _signature([origin["id"], origin["spec_version"], run, candidate, content])


def _correction_delivery(db, origin, scope):
    policy = json.loads(origin["policy_override_json"])
    if origin["client_scope"] != scope:
        raise ValueError("correction_of requires an original workbench delivery")
    source_type = source_ref = None
    if origin["source_type"] == "panel_intake":
        delivery = {"panel_request": _approved_request(db, origin)}
        source_type, source_ref = "panel_correction", origin["source_ref"]
    elif origin["delivery_batch"] and all(policy.get(field) for field in ("chat_signature", "first_submitted_at")):
        delivery = {"delivery_batch": origin["delivery_batch"]}
    else:
        raise ValueError("correction_of requires an original workbench delivery")
    delivery.update(
        first_submitted_at=original_submission(db, origin, policy),
        correction_of=origin["id"],
        workspace_reworks=1,
    )
    if (target := declared_target(origin)) is not None:
        delivery["availability_target"] = target
    return policy, delivery, source_type, source_ref


def create_cards(views, slug, body, approver):
    if not approver:
        raise ApprovalDenied("read-only workbench")
    if not isinstance(body, dict) or set(body) != {"cards"}:
        raise ValueError("expected cards")
    cards = body["cards"]
    if not isinstance(cards, list) or not 1 <= len(cards) <= 50:
        raise ValueError("expected 1-50 cards")
    scan_input(cards)
    keys = set()
    briefs, scopes, groups, lanes = {}, {}, {}, {}
    for card in cards:
        if not isinstance(card, dict) or card.keys() - {
            "key",
            "title",
            "description",
            "human_brief",
            "after",
            "requires",
            "correction_of",
            "focus",
            "group",
            "mode",
            "sources",
            "deliverable",
            "acceptance",
            "observations",
            "intent",
            "verification_profile",
            "availability_target",
            "write_scope",
            "serial_group",
            "lane",
        }:
            raise ValueError("invalid card")
        key, title = card.get("key"), card.get("title")
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", key)
            or key in keys
        ):
            raise ValueError("invalid or duplicate card key")
        if "human_brief" in card:
            briefs[key] = validate_brief(card["human_brief"])
        if "group" in card:
            groups[key] = _group(card["group"])
        after = card.get("after", [])
        if (
            not isinstance(after, list)
            or any(not isinstance(k, str) or k not in keys for k in after)
            or len(after) != len(set(after))
        ):
            raise ValueError("dependencies must refer to earlier cards in this batch")
        requires = card.get("requires", [])
        if not isinstance(requires, list) or any(
            not isinstance(edge, dict)
            or not isinstance(edge.get("task"), str) or not edge["task"].strip()
            or not isinstance(edge.get("reason"), str) or not 1 <= len(edge["reason"].strip()) <= 350
            for edge in requires
        ):
            raise ValueError("invalid artifact dependencies")
        for edge in requires:
            validate_input(edge)
        if "correction_of" in card and not (
            isinstance(card["correction_of"], str) and card["correction_of"].strip()
        ):
            raise ValueError("invalid correction_of task reference")
        if card.get("intent", "artifact") not in ("change_behavior", "verify", "artifact"):
            raise ValueError("invalid delivery intent")
        if "verification_profile" in card and not (
            isinstance(card["verification_profile"], str) and PROFILE_NAME.fullmatch(card["verification_profile"])
        ):
            raise ValueError("invalid verification profile")
        if "availability_target" in card:
            validate_target(card["availability_target"])
        if "focus" in card and card["focus"] not in FOCUS:
            raise ValueError("invalid focus")
        if (
            not isinstance(title, str)
            or len(title) > 600
            or not business_text(title, "")
        ):
            raise ValueError("invalid title")
        description = card.get("description", "")
        if not isinstance(description, str) or len(description) > 12000:
            raise ValueError("invalid description")
        lanes[key] = task_lane(card)
        validate_observations(card.get("observations", []))
        deliverable = card.get("deliverable")
        if deliverable is not None and deliverable not in ("text","file","code","browser","computer","readback"):
            raise ValueError("invalid deliverable")
        acceptance = card.get("acceptance", [])
        if not isinstance(acceptance, list):
            raise ValueError("invalid acceptance")
        criteria = [Criterion.model_validate_json(json.dumps(item)) for item in acceptance]
        if not all(map(criterion_executable, criteria)):
            raise ValueError("invalid acceptance criterion")
        mode = card.get("mode", "implementation")
        sources = card.get("sources", {})
        if mode not in ("regression", "import", "implementation") or not isinstance(
            sources, dict
        ):
            raise ValueError("invalid task execution mode")
        if mode == "import" and not sources:
            raise ValueError("import tasks require source paths and commits")
        if mode == "regression" and sources:
            raise ValueError("regression cards only use the executable baseline")
        if any(
            not isinstance(path, str)
            or not path or not path.isprintable()
            or PurePosixPath(path).is_absolute()
            or any(part.casefold() in ("", ".", "..", ".git") for part in path.split("/"))
            or not isinstance(sha, str)
            or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha)
            for path, sha in sources.items()
        ):
            raise ValueError("invalid source references")
        if "write_scope" in card:
            scopes[key] = write_paths(card["write_scope"])
        elif sources:
            scopes[key] = write_paths(list(sources))
        else:
            scopes[key] = described_write_scope(description)
        if lanes[key] == "run_queue":
            validate_run_queue(description, scopes[key], criteria)
        if mode == "import" and out_of_scope(sources, scopes[key]):
            raise ValueError("修改范围必须覆盖导入清单")
        if "serial_group" in card and (
            not isinstance(card["serial_group"], str)
            or not re.fullmatch(r"[\w-]{1,100}", card["serial_group"], re.ASCII)
        ):
            raise ValueError("无效的串行组")
        keys.add(key)
    ledger = views.ledger
    pending_briefs = []
    with ledger._write() as db:
        project = views._project_row(db, slug)
        existing = project_tasks(db, project["id"])
        scope = db.execute(
            "SELECT client_scope FROM projects WHERE id=?", (project["id"],)
        ).fetchone()[0]
        batch = hashlib.sha256(json.dumps([project["id"], sorted(keys)]).encode()).hexdigest()
        db.execute("SAVEPOINT card_batch")
        ids, receipts = {}, []
        numbers = None
        for card in cards:
            key = card["key"]
            task_id = hashlib.sha256(
                f"chat-task/{project['id']}/{key}".encode()
            ).hexdigest()
            signature = _signature(card)
            alias_path = f'$.correction_keys."{task_id}"'
            row = db.execute(
                """SELECT id,task_number,
                    json_extract(policy_override_json,'$.chat_signature') AS signature,
                    json_extract(policy_override_json,'$.correction_of') AS origin FROM tasks t WHERE id=?""",
                (task_id,),
            ).fetchone()
            if row is None:
                row = db.execute(
                    """SELECT id,task_number,
                        json_extract(policy_override_json,?) AS signature,
                        json_extract(policy_override_json,'$.correction_of') AS origin
                        FROM tasks t WHERE project_id=? AND json_extract(policy_override_json,?) IS NOT NULL""",
                    (alias_path, project["id"], alias_path),
                ).fetchone()
            origin = None
            delivery = {}
            source_type = source_ref = None
            if row:
                if not _same_submission(card, signature, row, existing):
                    raise VersionConflict("creation key reused with different content")
            elif "correction_of" in card:
                origin = resolve_task(existing, card["correction_of"])
                if (origin["recursion_depth"] or origin["state"] == "Cancelled") and (
                    reason := derivation_limit(db, origin)
                ):
                    db.execute("ROLLBACK TO card_batch")
                    allow_derivation(db, origin, now=ledger._clock().isoformat(), reason=reason)
                    return {"kind": "recursion_capped", "error": reason}
                policy, delivery, source_type, source_ref = _correction_delivery(db, origin, scope)
                fingerprint = _correction_fingerprint(db, origin, policy, card, ids, existing)
                delivery["correction_fingerprint"] = fingerprint
                row = db.execute(
                    """SELECT id,task_number FROM tasks t WHERE project_id=? AND client_scope=?
                        AND json_extract(policy_override_json,'$.correction_fingerprint')=?""",
                    (project["id"], scope, fingerprint),
                ).fetchone()
                if row:
                    # Reserve this submission key without changing the reused task's version or run.
                    db.execute("UPDATE tasks SET policy_override_json=json_patch(policy_override_json,?) WHERE id=?",
                               (json.dumps({"correction_keys": {task_id: signature}}), row["id"]))
            if row:
                task_id, number = row["id"], row["task_number"]
            else:
                submitted = ledger._clock().isoformat()
                if origin is not None and (reason := derivation_limit(db, origin)):
                    db.execute("ROLLBACK TO card_batch")
                    allow_derivation(db, origin, now=submitted, reason=reason)
                    return {"kind": "recursion_capped", "error": reason}
                if numbers is None:
                    numbers = iter(allocate_task_numbers(db, project["id"], len(cards)))
                number = next(numbers)
                if origin is None:
                    delivery = {"first_submitted_at": submitted, "delivery_batch": batch}
                description = card.get("description", "")
                kind = classify(card["title"], description, card)
                state, archetype, flags = TASK_LANES[lanes[key]]
                mode = card.get("mode", "implementation")
                intent = normalize_delivery_intent(
                    card.get("intent"), deliverable=card.get("deliverable"), mode=mode
                )
                db.execute(
                    """INSERT INTO tasks(id, project_id, title, raw_request, description, client_scope,
                        source_type, source_ref, state, archetype, policy_override_json, acceptance_criteria_json,
                        required_capabilities_json, updated_at, human_brief_json, write_scope_json, origin_task_id, recursion_depth)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        task_id,
                        project["id"],
                        card["title"].strip(),
                        description,
                        description,
                        scope,
                        source_type,
                        source_ref,
                        state,
                        archetype,
                        json.dumps(
                            {
                                "task_number": number,
                                "task_type": kind,
                                "chat_signature": signature,
                                **delivery,
                                **flags,
                                **({"deliverable":card["deliverable"]} if card.get("deliverable") else {}),
                                **({"observations": card["observations"]} if card.get("observations") else {}),
                                "execution_mode": mode,
                                **({"focus": card["focus"]} if card.get("focus") else {}),
                                **({"group": groups[key]} if key in groups else {}),
                                **({"intent": intent} if intent is not None else {}),
                                **{field: card[field] for field in ("verification_profile", "availability_target", "serial_group") if field in card},
                                "dependency_inputs": {
                                    resolve_task(existing, edge["task"])["id"]: edge["input"]
                                    for edge in card.get("requires", []) if "input" in edge
                                },
                                "dependency_reasons": {
                                    resolve_task(existing, edge["task"])["id"]: edge["reason"]
                                    for edge in card.get("requires", [])
                                },
                                **(
                                    {"builder_sources": card["sources"]}
                                    if card.get("sources")
                                    else {}
                                ),
                            }
                        ),
                        json.dumps(card.get("acceptance", []),ensure_ascii=False),
                        json.dumps([kind]),
                        submitted,
                        json.dumps(briefs.get(key) or generate_brief(card["title"], description), ensure_ascii=False),
                        json.dumps(scopes[key], ensure_ascii=False),
                        origin["id"] if origin is not None else None,
                        int(origin is not None),
                    ),
                )
                if key not in briefs:
                    pending_briefs.append((task_id, 1))
                if origin is not None:
                    _link(db, task_id, origin["id"], "related")
                    if origin["state"] == "Done":
                        record_friction(
                            db, task_id=origin["id"], spec_version=origin["spec_version"],
                            kind=FrictionKind.DONE_REOPENED, source=task_id,
                            details={"correction_task": task_id},
                            created_at=submitted,
                        )
                for dep in card.get("after", []):
                    db.execute(
                        "INSERT INTO task_dependencies(task_id,blocker_task_id,relation_type) VALUES(?,?,'hard_blocks')",
                        (task_id, ids[dep]),
                    )
                for edge in card.get("requires", []):
                    _link(db, task_id, resolve_task(existing, edge["task"])["id"])
            ids[key] = task_id
            receipts.append({"task_key": public_key(task_id), "task_number": number})
        _check_dependencies(db, project["id"])
    schedule_human_briefs(ledger, pending_briefs)
    return {"project": slug, "cards": receipts}
