"""Adapt HTTP workspace requests and existing host integrations to workspace runs."""

import sys
from time import sleep

from ..bots.context import project_assets
from ..workspace_runs import service
from ..workspace_runs.service import _save as _save
from .host_check_process import cancel_check
from .manual_acceptance import open_pending_gate
from .project_memory import receipt_facts
from .recovery import (
    already_repaired,
    link_failed_scenarios,
    queue_diagnosis,
    recovery_action,
)
from .starts import (
    agents,
    project_pickup_candidate,
    project_pickup_lag,
    project_pickup_request,
)
from .verification_profiles import probe_profile, profile_key, retained_business_report
from .viewmodels import public_key
from .workspace_budget import budget_tail
from .workspace_checks import (
    backfill_pickup_lanes,
    bound_workspace_run,
    builder_candidate,
    builder_pass,
    candidate_check_environment,
    current_integration_base,
    integration_assertion_key,
    integration_conflicts,
    pickup_issue,
    promoted_workspace_result,
    registered_workspace_checks,
    retained_integration_failure,
    verify_workspace_candidate,
    workspace_check_revision,
)
from .workspace_conflict import changed_paths, resolution_for
from .workspace_delivery import finish_delivery, terminal_candidate

# The console supplies its existing host operations to the ledger service.
_host = sys.modules[__name__]


def poll(ledger, *, project_roots=None, usage_snapshot=None):
    return service.poll(_host, ledger, project_roots=project_roots, usage_snapshot=usage_snapshot)


def report(ledger, data, *, analysis_state=None, approver=None):
    return service.report(_host, ledger, data, analysis_state=analysis_state, approver=approver)


def handoff(ledger, data):
    return service.handoff(_host, ledger, data)


def recheck(views, slug, task_key, key, *, verification_revision=None, original_candidate=None):
    return service.recheck(_host, views.ledger, _task_lookup(views, slug, task_key), key,
                           verification_revision=verification_revision, original_candidate=original_candidate)


def stop(views, slug, task_key):
    return service.stop(views.ledger, _task_lookup(views, slug, task_key))


def _task_lookup(views, slug, task_key):
    def lookup(db):
        project = views._project_row(db, slug)
        db.create_function("public_key", 1, public_key, deterministic=True)
        row = db.execute(
            """SELECT t.*,p.repo_path,p.default_branch,p.policy_json AS project_policy
               FROM tasks t JOIN projects p ON p.id=t.project_id
               WHERE t.project_id=? AND public_key(t.id)=?""",
            (project["id"], task_key),
        ).fetchone()
        if not row:
            raise KeyError(task_key)
        return row

    return lookup


def _schedule_review(ledger, task, thread):
    service._schedule_review(_host, ledger, task, thread)


def _reconcile_delivery(ledger, task, thread):
    service._reconcile_delivery(_host, ledger, task, thread)


def _publish_delivery(ledger, row, job, result, baseline):
    service._publish_delivery(_host, ledger, row, job, result, baseline)


def recheck_observation(ledger, thread, identifier):
    from .viewmodels import ViewModels
    from .workspace_evidence import observe

    return observe(ViewModels(ledger), {"thread": thread, "observation": identifier},
                   recheck=True)["observation"]
