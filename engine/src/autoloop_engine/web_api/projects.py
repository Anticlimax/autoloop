"""Manage local Git projects without sharing runner or repository credentials."""

import hashlib
import json
import re
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from subprocess import CalledProcessError, SubprocessError
from uuid import uuid4

from ..bots.context import TaskSlice
from ..bots.storage import BotNotInitialized, BotStore, local_git, read_asset
from ..daemon.api import scan_input
from ..daemon.evolution import (
    memory_service,
    open_review,
    record_nightly_friction,
    settle,
    settle_approved,
)
from ..daemon.inbox import SHANGHAI, DecisionInbox
from ..daemon.local import config, wake
from ..db.ledger import ApprovalDenied, _timestamp
from ..drill.project import evolution_replay, no_sample_details, recovery
from ..drill.runner import DrillAction, DrillCase, DrillKind, DrillRunner, DrillStep
from ..memory.decision import rule_decision, rule_source_tasks
from ..memory.reflection import normalize_reflection_dates
from ..memory.reflection_model import reflection_outcome_summary
from ..merge.worktree import INTEGRATION_BRANCH, WorktreeManager
from ..models import ProjectBot, RoleProfile, WorkerRole
from ..onboarding.verification import project_verification
from ..release.gc import run_gc, worktree_gc_options
from .project_memory import receipt_facts
from .viewmodels import business_text, public_key

_ROUTE = re.compile(
    r"/api/projects/([a-zA-Z0-9_-]{1,100})/(update|delete|memory|drill)\Z"
)


def _skill_metadata(slug, content):
    metadata, body = {}, content
    lines = content.splitlines()
    if lines and lines[0] == "---" and "---" in lines[1:]:
        end = lines.index("---", 1)
        body = "\n".join(lines[end + 1:])
        for line in lines[1:end]:
            key, _, value = line.partition(":")
            if key in {"title", "description"}:
                value = value.strip()
                if value.startswith('"'):
                    try:
                        value = json.loads(value)
                    except ValueError:
                        pass
                elif value.startswith("'") and value.endswith("'"):
                    value = value[1:-1].replace("''", "'")
                if isinstance(value, str) and value not in {"|", ">", "|-", ">-", "|+", ">+"}:
                    metadata[key] = value
    heading = re.search(r"^# (.+)$", body, re.MULTILINE)
    title = metadata.get("title") or (heading[1].strip() if heading else slug)
    summary = metadata.get("description") or next((
        line.strip() for line in body.splitlines() if line.strip() and not line.startswith("#")
    ), "")
    return title, summary[:280]


class Projects:
    def __init__(self, ledger, approver):
        self.ledger = ledger
        self.approver = approver
        self.state = ledger.path.parent
        self.bots = BotStore(self.state / "bots")

    @staticmethod
    def route(method, path):
        if path == "/api/projects" and method in {"GET", "POST"}:
            return ("list" if method == "GET" else "create", None)
        if match := re.fullmatch(r"/api/projects/([a-zA-Z0-9_-]{1,100})/worktrees(/gc)?", path):
            slug, gc = match.groups()
            if method == ("POST" if gc else "GET"):
                return ("worktree_gc" if gc else "worktree_health"), slug
        if method == "POST" and (
            match := re.fullmatch(
                r"/api/projects/([a-zA-Z0-9_-]{1,100})/memory/([a-f0-9]{32})/decide",
                path,
            )
        ):
            return "memory_decide", match.groups()
        if method == "POST" and (
            match := re.fullmatch(r"/api/projects/([a-zA-Z0-9_-]{1,100})/memory/generate", path)
        ):
            return "memory_generate", match[1]
        if match := _ROUTE.fullmatch(path):
            slug, action = match.groups()
            if method == ("GET" if action == "memory" else "POST"):
                return action, slug
        return None

    @staticmethod
    def view(row):
        return {
            "slug": public_key(row["slug"]),
            "name": row["name"],
            "repo_path": row["repo_path"],
            "default_branch": row["default_branch"],
            "integration_branch": row["integration_branch"],
            "max_concurrent": row["max_concurrent"],
            "paused": bool(row["paused"] or json.loads(row["policy_json"]).get("dispatch_paused")),
            "pause_mode": json.loads(row["policy_json"]).get("pause_mode"),
            "verification_profile": project_verification(row["slug"], row["repo_path"]),
        }

    @staticmethod
    def row(db, slug):
        row = db.execute("SELECT * FROM projects WHERE slug = ?", (slug,)).fetchone()
        if row is None:
            raise KeyError(slug)
        return row

    def handle(self, route, body):
        action, slug = route
        if action in {"worktree_health", "worktree_gc"}:
            if action == "worktree_gc" and body not in ({"action": "preview"}, {"action": "apply"}):
                raise ValueError("expected a worktree GC action of preview or apply")
            apply = body == {"action": "apply"}
            if apply and not self.approver:
                raise ApprovalDenied("this host offers read-only project access")
            with closing(self.ledger._connect()) as db:
                row = dict(self.row(db, slug))
            config_path = self.state / "native-runner.json"
            options = worktree_gc_options(self.state, config(config_path) if config_path.exists() else {})
            report = run_gc(
                repos=[{**row, "protected_paths": (self.state,)}],
                ledger_path=self.ledger.path, dry_run=not apply, **options,
            )["worktrees"][0]
            if action == "worktree_gc":
                return report
            return {
                "project_slug": report["project_slug"],
                "active_count": report["active_count"],
                "pending_gc_count": report["candidate_count"],
                "archived_count": report["archived_count"],
                "archive_ttl_days": report["archive_ttl_days"],
                "archived": report["archived"],
            }
        if action in {"list", "memory"}:
            with closing(self.ledger._connect()) as db:
                if action == "list":
                    return {
                        "projects": [
                            self.view(row)
                            for row in db.execute(
                                "SELECT * FROM projects ORDER BY name, slug"
                            )
                        ]
                    }
                return self.memory(db, self.row(db, slug))
        if not self.approver:
            raise ApprovalDenied("this host offers read-only project access")
        scan_input(body)
        if type(body) is not dict:
            raise ValueError("expected a project object")
        if action == "create":
            value = self.create(body)
        elif action == "memory_decide":
            value = self.adopt(*slug, body)
        elif action == "memory_generate":
            if body != {}:
                raise ValueError("expected an empty object")
            with closing(self.ledger._connect()) as db:
                row = self.row(db, slug)
            settle_approved(self.ledger, self.state, row)
            since = self.ledger._clock().astimezone(SHANGHAI) - timedelta(days=2)
            record_nightly_friction(self.ledger, row, since)
            value = {"proposals": []}
        elif action == "drill":
            value = self.drill(slug, body)
        else:
            with self.ledger._write() as db:
                row = self.row(db, slug)
                if action == "delete":
                    if (
                        body
                        or db.execute(
                            "SELECT 1 FROM tasks WHERE project_id = ? LIMIT 1",
                            (row["id"],),
                        ).fetchone()
                    ):
                        raise ValueError(
                            "pause projects with recorded work to retain their history"
                        )
                    db.execute(
                        "DELETE FROM audit_reports WHERE project_id = ?", (row["id"],)
                    )
                    db.execute("DELETE FROM projects WHERE id = ?", (row["id"],))
                    value = {"deleted": slug}
                else:
                    value = self.update(db, row, body)
        wake(self.state)
        return value

    def create(self, body):
        if (
            not {"name", "repo_path"}
            <= body.keys()
            <= {
                "name",
                "repo_path",
                "default_branch",
                "integration_branch",
                "max_concurrent",
                "create_if_missing",
            }
        ):
            raise ValueError("invalid project fields")
        name = body["name"]
        location = body["repo_path"]
        if not isinstance(name, str) or not 0 < len(name.strip()) <= 100:
            raise ValueError("invalid project name")
        if not isinstance(location, str) or not Path(location).is_absolute():
            raise ValueError("select a local repository")
        repo = Path(location).resolve(strict=True)
        if (
            Path(local_git(repo, "rev-parse", "--show-toplevel").decode().strip())
            != repo
        ):
            raise ValueError("select the root of a local Git checkout")
        if body.get("integration_branch", INTEGRATION_BRANCH) != INTEGRATION_BRANCH:
            raise ValueError("project integration uses the dedicated local branch")
        if type(body.get("create_if_missing", True)) is not bool:
            raise ValueError("invalid registration option")
        manager = WorktreeManager(repo, protected_paths=(self.state,))
        digest = hashlib.sha256(str(manager.common_dir).encode()).hexdigest()
        project_id, slug = f"project-{digest}", f"project-{digest[:20]}"
        concurrent = body.get("max_concurrent", 1)
        if type(concurrent) is not int or not 1 <= concurrent <= 8:
            raise ValueError("choose between one and eight active tasks")
        with manager.lock(), self.ledger._write() as db:
            for row in db.execute("SELECT * FROM projects"):
                registered = Path(row["repo_path"])
                if registered == repo or (
                    registered.is_dir()
                    and WorktreeManager(registered).common_dir == manager.common_dir
                ):
                    return self.view(row)
            if not body.get("create_if_missing", True):
                raise KeyError(repo)
            branch = body.get("default_branch")
            if branch is None:
                branch = (
                    local_git(repo, "symbolic-ref", "--short", "HEAD").decode().strip()
                )
            self.branch(repo, branch)
            if manager.integration_checked_out() or branch == INTEGRATION_BRANCH:
                raise ValueError("choose a separate default branch")
            try:
                manager.verified_base()
            except CalledProcessError:
                commit = (
                    local_git(
                        repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"
                    )
                    .decode()
                    .strip()
                )
                local_git(
                    repo,
                    "update-ref",
                    f"refs/heads/{INTEGRATION_BRANCH}",
                    commit,
                    "0" * len(commit),
                )
            project = ProjectBot(
                project_id,
                slug,
                name.strip(),
                project_id,
                str(repo),
                branch,
                INTEGRATION_BRANCH,
                concurrent,
            )
            if self.bots._root(slug).exists():
                self.bots.load(slug, client_scope=project_id)
            else:
                self.bots.initialize(project)
            db.execute(
                """INSERT INTO projects (id, slug, name, client_scope, repo_path, default_branch,
                       integration_branch, max_concurrent, paused)
                   VALUES (:id, :slug, :name, :client_scope, :repo_path, :default_branch,
                       :integration_branch, :max_concurrent, :paused)""",
                asdict(project),
            )
            return self.view(self.row(db, slug))

    @staticmethod
    def branch(repo, value):
        if not isinstance(value, str) or not re.fullmatch(
            r"[A-Za-z0-9_][\w./-]{0,180}", value
        ):
            raise ValueError("invalid local branch")
        local_git(Path(repo), "rev-parse", "--verify", f"refs/heads/{value}^{{commit}}")

    def update(self, db, row, body):
        if not body or body.keys() - {
            "name",
            "paused",
            "max_concurrent",
            "default_branch",
        }:
            raise ValueError("invalid project update fields")
        name = body.get("name", row["name"])
        paused = body.get("paused", bool(row["paused"]))
        concurrent = body.get("max_concurrent", row["max_concurrent"])
        branch = body.get("default_branch", row["default_branch"])
        if (
            not isinstance(name, str)
            or not 0 < len(name.strip()) <= 100
            or type(paused) is not bool
            or type(concurrent) is not int
            or not 1 <= concurrent <= 8
            or branch == row["integration_branch"]
        ):
            raise ValueError("invalid project settings")
        if branch != row["default_branch"]:
            self.branch(row["repo_path"], branch)
            if db.execute(
                "SELECT 1 FROM tasks WHERE project_id = ? AND state IN ('InProgress','InReview','Merging')",
                (row["id"],),
            ).fetchone():
                raise ValueError(
                    "wait for current work before changing the default branch"
                )
        db.execute(
            "UPDATE projects SET name = ?, paused = ?, max_concurrent = ?, default_branch = ? WHERE id = ?",
            (name.strip(), paused, concurrent, branch, row["id"]),
        )
        return self.view(self.row(db, row["slug"]))

    def memory(self, db, row):
        soul, memory, skills, skill_docs = None, None, [], []
        try:
            bot = self.bots.load(row["slug"], client_scope=row["client_scope"])
        except BotNotInitialized:
            pass
        else:
            soul = read_asset(bot.root, "SOUL.md", self.bots.scanner)
            memory = read_asset(bot.root, "MEMORY.md", self.bots.scanner)
            if memory:
                memory = normalize_reflection_dates(memory)
            skills = sorted(
                str(path.parent.relative_to(bot.root / "skills"))
                for path in (bot.root / "skills").glob("*/SKILL.md")
                if not path.is_symlink() and not path.parent.is_symlink()
            )
            for slug in skills:
                relative = f"skills/{slug}/SKILL.md"
                path = bot.root / relative
                try:
                    if not path.is_file():
                        continue
                    content = read_asset(bot.root, relative, self.bots.scanner)
                    updated_at = _timestamp(datetime.fromtimestamp(path.stat().st_mtime, UTC))
                except (OSError, ValueError):
                    continue
                if content is not None:
                    title, summary = _skill_metadata(slug, content)
                    skill_docs.append({"slug": slug, "title": title, "summary": summary,
                                       "content": content, "updated_at": updated_at})
        facts = receipt_facts(self.ledger, row["id"], row["client_scope"])
        if facts:
            memory = f"{memory}\n\n{facts}" if memory else facts
        proposals = db.execute(
            """SELECT id, kind, status, diff_json FROM evolution_proposals
               WHERE project_id = ? AND status IN ('pending', 'adopted')
               ORDER BY created_at DESC, rowid DESC LIMIT 25""",
            (row["id"],),
        ).fetchall()
        drill_reports = []
        for report in db.execute(
            """SELECT summary_json, created_at FROM drill_reports WHERE project_id=?
               ORDER BY created_at DESC, rowid DESC LIMIT 20""",
            (row["id"],),
        ):
            summary = json.loads(report["summary_json"])
            drill_reports.append({**summary, **no_sample_details(summary), "created_at": report["created_at"]})
        return {
            "soul": soul,
            "memory": memory,
            "skills": skills,
            "skill_docs": skill_docs,
            "drill_reports": drill_reports,
            "friction_signals": self.friction_signals(db, row),
            "proposals": [self.proposal_view(db, row, item) for item in proposals],
        }

    def friction_signals(self, db, project):
        signals = dict(db.execute(
            "SELECT kind, count(*) FROM friction_signals WHERE project_id = ? GROUP BY kind",
            (project["id"],),
        ))
        receipts = []
        for row in db.execute(
            """SELECT f.id, f.task_id, f.spec_version, f.kind,
                      json_extract(f.details_json, '$.reflection_outcome') AS outcome,
                      COALESCE(json_extract(t.policy_override_json, '$.task_number'),
                               json_extract(t.policy_override_json, '$.linear_migration.task_number')) AS number
               FROM friction_signals f
               LEFT JOIN tasks t ON t.id=f.task_id AND t.project_id=f.project_id
               WHERE f.project_id=? AND (f.task_id IS NULL OR t.client_scope=?)
                 AND json_type(f.details_json, '$.reflection_outcome')='object'
               ORDER BY json_extract(f.details_json, '$.reflection_outcome.recorded_at') DESC, f.rowid DESC""",
            (project["id"], project["client_scope"]),
        ):
            outcome = reflection_outcome_summary(json.loads(row["outcome"]), self.bots.scanner)
            if outcome is not None:
                receipts.append({
                    "id": row["id"],
                    "task_id": public_key(row["task_id"]) if row["task_id"] else None,
                    "task_number": business_text(row["number"], "") or None,
                    "spec_version": row["spec_version"],
                    "kind": row["kind"],
                    "reflection_outcome": outcome,
                })
        if receipts:
            signals["reflection_outcomes"] = receipts
        return signals

    @staticmethod
    def proposal_view(db, project, item):
        patch = json.loads(item["diff_json"])
        sources = patch.get("sources", [])
        diff = patch.get("diff", [])
        if review := patch.get("reflection"):
            title = review["skill_title"] if review.get("kind") == "skill" else review["title"]
            summary = f'根因：{review["root_cause"]} 建议：{review["actionable_rule"]}'
        else:
            tasks = rule_source_tasks(db, project["id"], project["client_scope"], patch)
            if item["kind"] == "project_guidance":
                decision = rule_decision(patch, tasks, "adopt")
                title, summary = decision["title"], decision["business_context"]
            else:
                label = "项目技能更新" if item["kind"] == "skill" else "项目经验整理"
                title = next((f'{label} · {task["title"][:45]}' for task in tasks), label)
                summary = " ".join(dict.fromkeys(
                    f'根因：{source["diagnosis"]}。建议：{source["advice"]}'
                    for source in sources if source.get("diagnosis") and source.get("advice")
                ))
                if not summary:
                    summary = " ".join(
                        line[1:].strip() for line in diff
                        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
                    )[:280] or "查看提案差异与来源记录。"
        return {
            "id": item["id"],
            "kind": item["kind"],
            "status": item["status"],
            "title": title,
            "summary": summary,
            "diff": diff,
            "sources": [
                {**source, "task_id": public_key(source["task_id"]) if source["task_id"] else None}
                for source in sources
            ],
        }

    def dismiss(self, slug, proposal_id):
        with self.ledger._write() as db:
            project = self.row(db, slug)
            proposal = db.execute(
                """SELECT status FROM evolution_proposals WHERE id=? AND project_id=?
                   AND json_extract(diff_json, '$.client_scope')=?""",
                (proposal_id, project["id"], project["client_scope"]),
            ).fetchone()
            if proposal is None:
                raise PermissionError("evolution proposal is outside the project scope")
            if proposal["status"] not in {"pending", "dismissed"}:
                raise ApprovalDenied("memory patch does not allow this decision")
            if proposal["status"] == "pending":
                db.execute("UPDATE evolution_proposals SET status='dismissed' WHERE id=?", (proposal_id,))
                db.execute(
                    """UPDATE decision_gates SET status='expired' WHERE id=?
                       AND status IN ('open', 'approved', 'awaiting_execution')""",
                    (f"memory-{proposal_id}",),
                )
        return {"id": proposal_id, "status": "dismissed", "dismissed": True}

    def adopt(self, slug, proposal_id, body):
        if body in ({"action": "dismiss"}, {"action": "ignore"}):
            return self.dismiss(slug, proposal_id)
        if body not in ({"action": "adopt"}, {"action": "forget"}, {"action": "rollback"}):
            raise ValueError("invalid memory decision")
        operation = "adopt" if body["action"] == "adopt" else "rollback"
        status_key = "adopted" if operation == "adopt" else "rolled_back"
        with closing(self.ledger._connect()) as db:
            row = self.row(db, slug)
        service = memory_service(self.ledger, self.state, row)
        proposal, audit = service.get(proposal_id)
        if proposal.status == status_key:
            return {status_key: True, "commit": audit[-1]["commit"]}
        eligible = ("pending", "applying") if operation == "adopt" else ("adopted", "reverting")
        if proposal.status not in eligible:
            raise ApprovalDenied("memory patch does not allow this decision")
        _, gate_id = open_review(self.ledger, service, row, proposal_id, self.approver, operation)
        with closing(self.ledger._connect()) as db:
            gate = db.execute("SELECT * FROM decision_gates WHERE id = ?", (gate_id,)).fetchone()
            can_confirm = self.ledger._can_confirm(db, gate, _timestamp(self.ledger._clock()))
        if can_confirm:
            DecisionInbox(self.ledger).decide(
                gate_id,
                host_approver=self.approver,
                approver_id=self.approver,
                option="A",
                note="",
                device="AutoLoop",
                key=uuid4().hex,
            )
        commit = settle(self.ledger, service, proposal_id, gate_id)
        if commit is None:
            raise ApprovalDenied("memory patch is waiting for a current decision")
        return {status_key: True, "commit": commit}

    def drill(self, slug, body):
        if not isinstance(body, dict) or body.keys() - {"kind"}:
            raise ValueError("select an available drill")
        kind = DrillKind(body.get("kind", DrillKind.ONBOARDING))
        with closing(self.ledger._connect()) as db:
            row = self.row(db, slug)
        runner = DrillRunner(self.bots, row["slug"], client_scope=row["client_scope"], ledger=self.ledger)
        try:
            if kind == DrillKind.ONBOARDING:
                report = self._onboarding_drill(row, runner)
            elif kind == DrillKind.RECOVERY:
                report = runner.run_isolated(kind, recovery)
            else:
                report = runner.run_isolated(kind, lambda ledger, bot: evolution_replay(ledger, bot, self.bots))
        except (OSError, ValueError, SubprocessError):
            report = runner.report_setup_failure(row, kind)
        details = {}
        if not report.passed and kind in (DrillKind.RECOVERY, DrillKind.EVOLUTION_REPLAY):
            with closing(self.ledger._connect()) as db:
                stored = db.execute("SELECT summary_json FROM drill_reports WHERE id=? AND project_id=?",
                                    (report.id, row["id"])).fetchone()
            details = no_sample_details(json.loads(stored["summary_json"]))
        return {
            "id": report.id, "passed": report.passed, "kind": report.kind,
            "is_drill": report.is_drill, **details,
        }

    def _onboarding_drill(self, row, runner):
        manager = WorktreeManager(
            row["repo_path"], default_branch=row["default_branch"]
        )
        commit = manager.verified_base()
        tracked = local_git(manager.repo, "ls-tree", "-r", "-z", commit).split(b"\0")
        representative = next(
            (
                item.split(b"\t", 1)[1].decode()
                for item in tracked
                if item.startswith((b"100644 blob ", b"100755 blob "))
            ),
            None,
        )
        if representative is None:
            raise ValueError("onboarding needs a tracked representative file")
        action = DrillStep(
            DrillAction.ASSERT,
            (
                "/bin/sh",
                "-c",
                'test "$AUTOLOOP_IS_DRILL" = true && test -s "$AUTOLOOP_DRILL_CONTEXT"'
                ' && test -f "$1" && ! test -w "$2"',
                "autoloop-drill",
                representative,
                str(manager.common_dir),
            ),
            timeout=5,
        )
        case = DrillCase(
            TaskSlice(row["id"], row["client_scope"], "onboarding", 1, ()),
            commit,
            (action,),
        )
        return runner.run(
            DrillKind.ONBOARDING,
            (case,),
            requested=RoleProfile(WorkerRole.AUDITOR, "local", "deterministic", "none"),
        )
