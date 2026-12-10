"""Gate delivery on an independently read HTTPS business receipt."""

import hashlib
import http.client
import io
import json
import re
from contextlib import closing
from urllib.parse import urlsplit

from ..db.ledger import _json, _timestamp
from ..memory.signals import FrictionKind, record_friction
from ..sandbox.secrets import CredentialScope, SecretAccessDenied
from ..workspace_runs.recheck_queue import queue_live_recheck
from ._endpoints import official_host
from .anti_mock import (
    EvidenceRealityTier,
    RealityDecision,
    RealityEvidence,
    RealityRequirement,
    verify_evidence_reality,
)

LIVE_GATE = re.compile(r"live-[0-9a-f]{40}\Z")
_KIND = "live_test_readback"
_LIMIT = 64 * 1024


def requires_live(task_id, task_policy, project_policy):
    project = (
        json.loads(project_policy)
        if isinstance(project_policy, str)
        else project_policy
    )
    return task_policy.get("focus") == "live" or task_id in project.get(
        "live_tests", {}
    )


def validate_contract(registered):
    if (
        type(registered) is not dict
        or set(registered)
        != {
            "spec_version",
            "target_env",
            "official_domains",
            "url",
            "receipt_id",
            "expected",
        }
        or type(registered["spec_version"]) is not int
    ):
        raise ValueError("真实回执验收条件无效")
    target, domains = registered["target_env"], registered["official_domains"]
    url, receipt_id, expected = (
        registered[name] for name in ("url", "receipt_id", "expected")
    )
    if (
        not isinstance(target, str)
        or not isinstance(domains, list)
        or not all(isinstance(domain, str) for domain in domains)
        or not isinstance(url, str)
        or not isinstance(receipt_id, str)
        or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,160}", receipt_id)
        or not isinstance(expected, dict)
        or not expected
        or any(type(value) not in (str, bool, int) for value in expected.values())
    ):
        raise ValueError("真实回执验收条件无效")
    requirement = RealityRequirement(
        EvidenceRealityTier.L3_LIVE_ENV_E2E, True, target, frozenset(domains)
    )
    parsed = urlsplit(url)
    if (
        official_host(url) not in requirement.official_domains
        or parsed.query
        or parsed.fragment
        or not parsed.path
    ):
        raise ValueError("真实回执地址须为明确登记的官方 HTTPS 端点")
    return requirement


def _binding(row, job):
    """Only the owning host registers the receipt contract in project policy."""
    task_policy = json.loads(row["policy_override_json"])
    project = (
        json.loads(row["project_policy"]) if "project_policy" in row.keys() else {}
    )
    registered = project.get("live_tests", {}).get(row["id"])
    if not requires_live(row["id"], task_policy, project):
        return None
    if (
        not isinstance(registered, dict)
        or registered.get("spec_version") != row["spec_version"]
    ):
        raise ValueError("当前任务版本缺少宿主登记的真实回执验收条件")
    if not job.get("thread") or not job.get("run"):
        raise ValueError("真实回执需要绑定本次任务运行")
    return registered, validate_contract(registered)


def _gate(row, job, candidate, contract):
    data = json.dumps(
        [
            row["id"],
            row["spec_version"],
            job["thread"],
            job["run"],
            candidate,
            contract,
        ],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "live-" + hashlib.sha256(data.encode()).hexdigest()[:40]


def delivery_readback(ledger, row, job, head):
    """Return a host receipt, a blocking result, or an empty result for ordinary cards."""
    try:
        bound = _binding(row, job)
    except (KeyError, TypeError, ValueError):
        return {
            "status": "review",
            "failure_kind": "evidence",
            "live_readback_required": True,
            "reason": "当前任务版本缺少有效的宿主真实回执验收条件",
        }
    if bound is None:
        return {}
    contract, _ = bound
    candidate = head or job.get("base") or "readback"
    gate = _gate(row, job, candidate, contract)
    with closing(ledger._connect()) as db:
        evidence = db.execute(
            "SELECT passed, summary FROM evidences WHERE id = ? AND kind = ?",
            (gate, _KIND),
        ).fetchone()
    if evidence and evidence["passed"]:
        return {"live_readback_receipt": gate}
    decision = (
        json.loads(evidence["summary"])["decision"]
        if evidence
        else "WAITING_FOR_SECURE_INPUT"
    )
    return {
        "status": "review",
        "failure_kind": "evidence",
        "live_readback_gate": gate,
        "live_readback_required": True,
        "live_readback_decision": decision,
        "reason": f"真实回执未通过（{decision}）。请通过本机安全入口录入本次回读凭据：{gate}",
    }


def fetch_receipt(contract, raw):
    """Make one read-only request to the registered endpoint. Never follow redirects."""
    bearer = raw.decode("ascii")
    if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,8192}", bearer):
        raise ValueError("invalid readback input")
    parsed = urlsplit(contract["url"])
    connection = http.client.HTTPSConnection(parsed.hostname, timeout=4)
    try:
        connection.request(
            "GET",
            parsed.path,
            headers={
                "Authorization": f"Bearer {bearer}",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "Cache-Control": "no-store",
            },
        )
        with connection.getresponse() as response:
            if (
                response.status != 200
                or response.headers.get_content_type() != "application/json"
            ):
                raise ValueError("readback endpoint did not return a JSON receipt")
            body = response.read(_LIMIT + 1)
            if len(body) > _LIMIT:
                raise ValueError("receipt exceeds the readback limit")
            return json.loads(body, object_pairs_hook=_unique_fields)
    finally:
        connection.close()


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate receipt field")
    return result


def _decision(contract, requirement, response):
    if not isinstance(response, dict):
        return RealityDecision.REJECT_EXTERNAL_RECEIPT
    values = response.get("business")
    verified = (
        response.get("receipt_id") == contract["receipt_id"]
        and isinstance(values, dict)
        and all(
            type(values.get(key)) is type(value) and values[key] == value
            for key, value in contract["expected"].items()
        )
    )
    try:
        tier = EvidenceRealityTier(response.get("reality_tier"))
    except (ValueError, TypeError):
        return RealityDecision.REJECT_REALITY_TIER
    model_endpoint, model_id = response.get("model_endpoint"), response.get("model_id")
    return verify_evidence_reality(
        requirement,
        RealityEvidence(
            reality_tier=tier,
            submit_gate_enabled=response.get("submit_gate_enabled") is True,
            model_endpoint=model_endpoint if isinstance(model_endpoint, str) else "",
            model_id=model_id if isinstance(model_id, str) else "",
            mock_llm=response.get("mock_llm") is not False,
            real_business_tools=response.get("real_business_tools") is True,
            target_env=response.get("target_env"),
            target_url=contract["url"],
            external_receipt_id=contract["receipt_id"],
            external_receipt_verified=verified,
        ),
    )


def _active(db, gate):
    row = db.execute(
        """SELECT t.*, p.policy_json AS project_policy, p.paused, p.slug
           FROM tasks t JOIN projects p ON p.id = t.project_id
           WHERE json_extract(t.policy_override_json, '$.workspace_run.live_readback_gate') = ?""",
        (gate,),
    ).fetchone()
    if not row or row["paused"] or row["state"] != "InReview":
        raise PermissionError("live-test gate has no current task")
    job = json.loads(row["policy_override_json"])["workspace_run"]
    if (
        job["status"] != "review"
        or job.get("emergency_stop")
        or job.get("superseded_spec_version")
    ):
        raise PermissionError("live-test gate has no current run")
    candidate = job.get("head") or job.get("base") or "readback"
    contract, requirement = _binding(row, job) or (None, None)
    if contract is None or _gate(row, job, candidate, contract) != gate:
        raise PermissionError("live-test gate differs from the current delivery")
    return row, job, candidate, contract, requirement


def secure_readback(ledger, store, gate, raw, state, *, project_id=None):
    """Consume a local one-shot input for the current host-owned delivery gate."""
    with closing(ledger._connect()) as db:
        row, job, candidate, contract, requirement = _active(db, gate)
        if (project_id is not None and row["project_id"] != project_id) or db.execute(
            "SELECT 1 FROM evidences WHERE id = ? AND passed = 1",
            (gate,),
        ).fetchone():
            raise PermissionError(
                "live-test gate is outside this supervisor or already satisfied"
            )
    scope = CredentialScope(
        row["project_id"],
        row["id"],
        row["spec_version"],
        gate,
        job["run"],
        "host-https",
        "receipt-readback",
        requirement.target_env,
        state,
    )
    ref = store.put_from_local_input(scope, io.BytesIO(raw), ttl=30)

    def authorize(current, ref_id):
        with closing(ledger._connect()) as db:
            active, _, _, _, _ = _active(db, gate)
            return active["project_id"] == current.project_id and ref_id == ref.id

    transported = False

    def observe(data):
        nonlocal transported
        response = fetch_receipt(contract, data)
        transported = True
        return _decision(contract, requirement, response)

    try:
        decision = store.run_readback(
            ref.id,
            scope,
            authorize=authorize,
            readback=observe,
        )
    except (OSError, ValueError, http.client.HTTPException, SecretAccessDenied):
        decision = RealityDecision.REJECT_EXTERNAL_RECEIPT
    finally:
        store.finish_run(scope.project_id, scope.run_id)

    receipt_key = hashlib.sha256(
        json.dumps(
            [
                contract["target_env"],
                urlsplit(contract["url"]).hostname,
                contract["receipt_id"],
            ]
        ).encode()
    ).hexdigest()
    with ledger._write() as db:
        active, active_job, _, _, _ = _active(db, gate)
        if (
            decision == RealityDecision.ACCEPTED
            and db.execute(
                """SELECT 1 FROM evidences e JOIN tasks t ON t.id = e.task_id
               WHERE t.project_id = ? AND e.kind = ? AND e.id != ? AND e.passed = 1
                 AND json_extract(e.summary, '$.receipt_key') = ?""",
                (row["project_id"], _KIND, gate, receipt_key),
            ).fetchone()
        ):
            decision = RealityDecision.REJECT_EXTERNAL_RECEIPT
        db.execute(
            """INSERT INTO evidences (id, task_id, spec_version, kind, commit_sha, passed, summary)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET passed = excluded.passed, summary = excluded.summary
               WHERE evidences.kind = excluded.kind AND evidences.passed = 0""",
            (
                gate,
                row["id"],
                row["spec_version"],
                _KIND,
                candidate,
                int(decision == RealityDecision.ACCEPTED),
                json.dumps(
                    {
                        "decision": decision,
                        "receipt_key": receipt_key,
                        "secret_ref": ref.id,
                    }
                ),
            ),
        )
        if transported and decision != RealityDecision.ACCEPTED:
            record_friction(
                db,
                task_id=row["id"],
                spec_version=row["spec_version"],
                kind=FrictionKind.INDEPENDENT_REVIEW_REJECTION,
                source=gate,
                details={"reason": decision},
                created_at=_timestamp(ledger._clock()),
            )
        if decision != RealityDecision.ACCEPTED:
            task_policy = json.loads(active["policy_override_json"])
            active_job.update(
                live_readback_decision=decision,
                reason=f"真实回执未通过（{decision}）。可通过本机安全入口重试：{gate}",
            )
            task_policy["workspace_run"] = active_job
            db.execute(
                "UPDATE tasks SET policy_override_json = ? WHERE id = ?",
                (_json(task_policy), active["id"]),
            )
        else:
            queue_live_recheck(db, active, gate)
    return {"secret_ref": ref.id, "decision": decision, "receipt": gate}
