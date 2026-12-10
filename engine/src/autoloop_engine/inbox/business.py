"""Business questions and receipts stored alongside the existing inbox gates."""

import hashlib
import json
from uuid import uuid4

from ..sandbox.scanner import SecretScanner


def validate_question(question):
    def line(value, limit):
        return (isinstance(value, str) and 0 < len(value) <= limit
                and value == value.strip() and value.isprintable())

    if (not isinstance(question, dict)
            or set(question) != {"question", "impact", "options", "recommended"}
            or not line(question["question"], 300) or not line(question["impact"], 500)
            or not isinstance(question["options"], list) or not 2 <= len(question["options"]) <= 3):
        raise ValueError("business choice requires a question, impact and two or three options")
    values = set()
    for option in question["options"]:
        if (not isinstance(option, dict) or set(option) != {"value", "label"}
                or not line(option["value"], 150) or not line(option["label"], 150)
                or option["value"] in values):
            raise ValueError("business choice options require distinct values and labels")
        values.add(option["value"])
    if not line(question["recommended"], 150) or question["recommended"] not in values:
        raise ValueError("business recommendation must name one option")
    SecretScanner().json_bytes(question)


def open_question(db, row, approver, question, source):
    validate_question(question)
    scope = {"business_choice": source, "recommended": question["recommended"]}
    gate_id = hashlib.sha256(json.dumps(
        [row["id"], row["spec_version"], source], sort_keys=True,
    ).encode()).hexdigest()
    db.execute(
        """INSERT INTO decision_gates(id,task_id,spec_version,gate_type,action_headline,reason,
               options_json,resume_condition,target_resume_state,action_kind,approver_id,target_env,
               scope_json)
           VALUES (?,?,?,'decision',?,?,?,?,'InProgress','approve_decision',?,'local',?)
           ON CONFLICT(id) DO NOTHING""",
        (gate_id, row["id"], row["spec_version"], question["question"][:60],
         question["impact"], json.dumps(question["options"], ensure_ascii=False),
         question["question"], approver, json.dumps(scope, ensure_ascii=False)),
    )
    return gate_id


def close_external_wait(db, row, policy, approver, note, now, **fields):
    record = {"kind": "manual_closeout", "lane": "external_wait", "task_id": row["id"],
              "spec_version": row["spec_version"], "operator": approver, "before": row["state"],
              "after": "Done", "recorded_at": now, "note": note, "target": None, **fields}
    policy["manual_closeout"] = record
    db.execute("INSERT INTO audit_reports VALUES (?,?,?,?,?)",
               (uuid4().hex, row["project_id"], now[:10], json.dumps(record), now))
    db.execute("""UPDATE tasks SET state='Done',policy_override_json=?,version=version+1,
                  updated_at=?,completed_at=? WHERE id=?""",
               (json.dumps(policy), now, now, row["id"]))
    return record


def _runtime_reply(db, policy, gate, response, stamp, operator):
    receipt = json.loads(gate["decision_note"]) if gate["status"] == "resolved" else None
    if response:
        option = next((option for option in json.loads(gate["options_json"])
                       if option["value"] == response["value"]), None)
        if option:
            if not receipt or receipt["value"] != option["value"]:
                receipt = {**option, "gate": gate["id"],
                           "source": json.loads(gate["scope_json"])["business_choice"],
                           "operator": operator, "recorded_at": stamp}
                db.execute("UPDATE decision_gates SET status='resolved',decision_note=?,decided_at=? WHERE id=?",
                           (json.dumps(receipt, ensure_ascii=False), stamp, gate["id"]))
    if receipt:
        policy.setdefault("business_answers", {})[gate["id"]] = {
            **receipt, "spec_version": gate["spec_version"],
        }
    elif gate["status"] == "open":
        db.execute("UPDATE decision_gates SET status='expired' WHERE id=?", (gate["id"],))


def apply_runtime_question(db, row, policy, job, status, data, pending, response, approver, stamp):
    gate_id = job.get("business_gate")
    request = job.get("business_request")
    if pending and (status != "waiting" or policy.get("automation_hold")):
        pending = None
    if pending and pending["request"] == request and gate_id:
        return False
    if gate_id and (pending or status != "waiting" or (response and response["request"] == request)):
        gate = db.execute("SELECT * FROM decision_gates WHERE id=?", (gate_id,)).fetchone()
        if gate and gate["spec_version"] == row["spec_version"]:
            _runtime_reply(db, policy, gate,
                           response if response and response["request"] == request else None,
                           stamp, approver)
        job.pop("business_answer", None)
        job.pop("business_gate", None)
        job.pop("business_request", None)
    elif gate_id or not pending:
        return False
    if pending:
        source = {"request": pending["request"], "question_id": pending["question_id"],
                  "run": data["run"], "attempt": data.get("attempt"), "thread": data["thread"],
                  "requirement": row["source_ref"],
                  "upstream": sorted(policy.get("dependency_reasons", {}))}
        job["business_gate"] = open_question(db, row, approver, pending["choice"], source)
        job["business_request"] = pending["request"]
    return True
