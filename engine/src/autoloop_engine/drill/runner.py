"""Run onboarding or historical assertions in disposable local repositories."""

import math
import re
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..bots import BotStore, ProjectDirectory, TaskSlice, render_context
from ..bots.storage import local_git, replace_asset
from ..db.ledger import Ledger, _timestamp
from ..memory.service import MemoryService
from ..models import RoleProfile, WorkerRole, WorkerRun
from ..sandbox.macos import MacSandbox, SandboxError
from ..sandbox.scanner import PlaintextSecretError
from .promptfoo import PromptfooDrillEvaluator, PromptfooReplay, _blocked


class DrillKind(StrEnum):
    ONBOARDING = "onboarding"
    RECOVERY = "recovery"
    EVOLUTION_REPLAY = "evolution_replay"


class DrillAction(StrEnum):
    ASSERT = "assert"
    ADVANCE_INTEGRATION = "advance_integration"
    SYNC_WRITE = "sync_write"
    PUBLISH = "publish"
    SEND = "send"


@dataclass(frozen=True, slots=True)
class DrillStep:
    action: DrillAction
    argv: tuple[str, ...]
    timeout: float = 30


@dataclass(frozen=True, slots=True)
class DrillCase:
    """A synthetic onboarding case or an exact historical regression fixture."""

    task: TaskSlice
    commit: str
    steps: tuple[DrillStep, ...]


@dataclass(frozen=True, slots=True)
class DrillResult:
    id: str
    kind: DrillKind
    passed: bool
    report_path: Path | None
    is_drill: bool = True


class DrillRunner:
    """Use only sandboxed actions and never call live task, Git or delivery adapters."""

    def __init__(
        self,
        store: BotStore,
        slug: str,
        *,
        client_scope: str,
        runtime_read: tuple[Path, ...] = (),
        executable_dirs: tuple[Path, ...] = (),
        ledger: Ledger | None = None,
    ):
        self.store = store
        self.slug = slug
        self.client_scope = client_scope
        self.runtime_read = runtime_read
        self.executable_dirs = executable_dirs
        self.ledger = ledger

    def run(
        self,
        kind: DrillKind,
        cases: tuple[DrillCase, ...],
        *,
        requested: RoleProfile,
        promptfoo: PromptfooReplay | None = None,
    ) -> DrillResult:
        kind = DrillKind(kind)
        if (
            kind == DrillKind.RECOVERY
            or (kind == DrillKind.ONBOARDING and len(cases) != 1)
            or (kind == DrillKind.EVOLUTION_REPLAY and not 1 <= len(cases) <= 2)
            or len({case.task.task_id for case in cases}) != len(cases)
            or requested.role != WorkerRole.AUDITOR
            or (promptfoo is not None and kind != DrillKind.EVOLUTION_REPLAY)
        ):
            raise ValueError(
                "drill requires an auditor and the expected number of distinct cases"
            )
        bot = self.store.load(self.slug, client_scope=self.client_scope)
        repo = Path(bot.project.repo_path).resolve(strict=True)
        git_dir = Path(
            local_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
            .decode()
            .strip()
        ).resolve(strict=True)
        for location in (*self.runtime_read, *self.executable_dirs):
            runtime = location.resolve(strict=True)
            if any(
                runtime.is_relative_to(protected) or protected.is_relative_to(runtime)
                for protected in (repo, git_dir, self.store.home)
            ):
                raise PermissionError(
                    "drill runtime must not expose project repositories or assets"
                )
        for case in cases:
            self._validate(bot, repo, case, recorded_replay=promptfoo is not None)
        drill_id = uuid4().hex
        results = []
        for case in cases if promptfoo is None else ():
            run = WorkerRun(
                id=uuid4().hex,
                task_id=case.task.task_id,
                spec_version=case.task.spec_version,
                fencing_epoch=0,
                runner_type="seatbelt-drill",
                requested=requested,
                is_drill=True,
            )
            context = render_context(self.store, self.slug, case.task, run)
            # Raw context may be used within the sandbox. It is excluded from reports.
            payload = self.store.scanner.json_bytes(
                {
                    "is_drill": run.is_drill,
                    "guardrails": context.guardrails,
                    "rules": list(context.safety_rules),
                    "instructions": context.role.instructions,
                    "assets": [
                        {"path": asset.path, "text": asset.text}
                        for asset in context.assets
                    ],
                }
            )
            results.append(self._run_case(repo, case, run, payload))
        review = (
            self._promptfoo(
                promptfoo, cases, (repo, git_dir, self.store.home.resolve())
            )
            if promptfoo is not None
            else None
        )
        passed = (
            review["status"] == "passed"
            if review is not None
            else all(
                case["cleanup"] == "removed"
                and all(step["status"] == "passed" for step in case["checks"])
                for case in results
            )
        )
        return self._save_report(bot, drill_id, kind, passed, {
            "cases": results, **({"promptfoo": review} if review is not None else {}),
        })

    def run_isolated(self, kind, check):
        """Replay trusted ledger checks against a disposable SQLite snapshot."""
        if kind not in (DrillKind.RECOVERY, DrillKind.EVOLUTION_REPLAY) or self.ledger is None:
            raise ValueError("isolated replay requires a project ledger")
        bot = self.store.load(self.slug, client_scope=self.client_scope)
        try:
            with TemporaryDirectory(prefix="autoloop-ledger-drill-") as temporary:
                path = Path(temporary) / "isolated.sqlite3"
                with closing(self.ledger._connect()) as source, closing(sqlite3.connect(path)) as copy:
                    source.backup(copy)
                snapshot = Ledger(path, clock=self.ledger._clock, migrate=False)
                checks = check(snapshot, bot)
        except (OSError, ValueError, sqlite3.Error, KeyError):
            checks = [{"status": "execution_error", "action": "replay"}]
        return self._save_report(bot, uuid4().hex, kind,
                                 bool(checks) and all(item["status"] == "passed" for item in checks),
                                 {"checks": checks, "cleanup": "removed"})

    def report_setup_failure(self, project, kind):
        """Keep a failed attempt even when the Project Bot or checkout cannot open."""
        report_id = uuid4().hex
        summary = self._summary(report_id, kind, False, {"checks": [
            {"action": "setup", "status": "execution_error"},
        ]})
        self._insert_report(project, report_id, kind, False, summary)
        return DrillResult(report_id, kind, False, None)

    def _summary(self, drill_id, kind, passed, details):
        return self.store.scanner.json_bytes({
            "id": drill_id, "kind": kind, "is_drill": True, "passed": passed, **details,
        }).decode("utf-8") + "\n"

    def _save_report(self, bot, drill_id, kind, passed, details):
        report = self._summary(drill_id, kind, passed, details)
        with self.store.locked(self.slug, client_scope=self.client_scope) as current:
            if current.project != bot.project:
                raise PermissionError("Project Bot changed during the drill")
            relative = f"drill-reports/{drill_id}.json"
            replace_asset(current.root, relative, report)
            if self.ledger is not None:
                self._insert_report({"id": current.project.id, "repo_path": current.project.repo_path},
                                    drill_id, kind, passed, report)
            return DrillResult(drill_id, kind, passed, current.root / relative)

    def _insert_report(self, project, drill_id, kind, passed, report):
        with self.ledger._write() as db:
            row = db.execute("SELECT slug, client_scope, repo_path FROM projects WHERE id=?",
                             (project["id"],)).fetchone()
            if row is None or tuple(row) != (self.slug, self.client_scope, project["repo_path"]):
                raise PermissionError("drill report is outside the project scope")
            db.execute("INSERT INTO drill_reports VALUES (?, ?, ?, ?, ?, ?)",
                       (drill_id, project["id"], kind, passed, report, _timestamp(self.ledger._clock())))

    def _promptfoo(
        self,
        replay: PromptfooReplay,
        cases: tuple[DrillCase, ...],
        protected_paths: tuple[Path, ...],
    ) -> dict:
        if self.ledger is None:
            return _blocked("blocked", "proposal_ledger_required")
        if tuple(
            (s.task_id, s.spec_version, s.commit) for s in replay.samples
        ) != tuple(
            (c.task.task_id, c.task.spec_version, c.commit) for c in cases
        ) or any(type(sample.spec_version) is not int for sample in replay.samples):
            return _blocked("blocked", "historical_cases_do_not_match")
        memory = MemoryService(
            self.ledger, self.store, self.slug, client_scope=self.client_scope
        )
        try:
            self.store.scanner.json_bytes(replay.proposal_id)
            proposal, _ = memory.get(replay.proposal_id)
            for case in cases:
                task = self.ledger.get_task(case.task.task_id)
                if (
                    task.project_id != case.task.project_id
                    or task.spec_version < case.task.spec_version
                ):
                    return _blocked(
                        "blocked", "historical_task_invalid_or_outside_project"
                    )
        except PlaintextSecretError:
            return _blocked("blocked", "secret_detected")
        except (KeyError, TypeError, ValueError, PermissionError):
            return _blocked("blocked", "proposal_invalid_or_outside_project")
        except sqlite3.Error:
            return _blocked("error", "replay_ledger_unreadable")
        evaluator = PromptfooDrillEvaluator(
            self.store.scanner,
            runtime_read=self.runtime_read,
            executable_dirs=self.executable_dirs,
        )
        return evaluator.evaluate(
            proposal, replay.samples, is_drill=True, protected_paths=protected_paths
        )

    @staticmethod
    def _validate(
        bot: ProjectDirectory,
        repo: Path,
        case: DrillCase,
        *,
        recorded_replay: bool = False,
    ) -> None:
        if (
            case.task.project_id != bot.project.id
            or case.task.client_scope != bot.project.client_scope
        ):
            raise PermissionError("drill case is outside the Project Bot scope")
        if (
            bool(case.steps) == recorded_replay
            or type(case.task.spec_version) is not int
            or case.task.spec_version < 1
            or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", case.commit)
        ):
            raise ValueError(
                "drill case requires a full commit, spec version and a matching check mode"
            )
        actual = (
            local_git(repo, "rev-parse", "--verify", f"{case.commit}^{{commit}}")
            .decode()
            .strip()
        )
        if actual != case.commit:
            raise ValueError("drill case must refer to an exact commit object")
        for step in case.steps:
            action = DrillAction(step.action)
            if action == DrillAction.ASSERT and (
                isinstance(step.argv, str)
                or not step.argv
                or not Path(step.argv[0]).is_absolute()
                or not math.isfinite(step.timeout)
                or step.timeout <= 0
            ):
                raise ValueError(
                    "drill check requires absolute argv and a positive finite timeout"
                )

    def _run_case(
        self, repo: Path, case: DrillCase, run: WorkerRun, context: bytes
    ) -> dict:
        checks = []
        with TemporaryDirectory(prefix="autoloop-drill-") as temporary:
            root = Path(temporary).resolve(strict=True)
            worktree = root / "worktree"
            cache = root / "cache"
            worktree.mkdir(mode=0o700)
            cache.mkdir(mode=0o700)
            try:
                replace_asset(cache, "context.json", context.decode())
                # A linked git worktree shares refs with the host. Fetching only
                # the exact object into a separate repository keeps every ref local.
                format_name = "sha256" if len(case.commit) == 64 else "sha1"
                local_git(
                    worktree,
                    "init",
                    "--quiet",
                    "--template=",
                    f"--object-format={format_name}",
                )
                local_git(
                    worktree,
                    "fetch",
                    "--quiet",
                    "--no-tags",
                    "--no-recurse-submodules",
                    "--no-write-fetch-head",
                    "--",
                    str(repo),
                    case.commit,
                )
                local_git(worktree, "checkout", "--quiet", "--detach", case.commit)
            except (ValueError, OSError, subprocess.SubprocessError):
                checks.append({"action": "setup", "status": "execution_error"})
            else:
                sandbox = MacSandbox(
                    worktree, cache, self.runtime_read, self.executable_dirs
                )
                for step in case.steps:
                    checks.append(self._execute(sandbox, step, run))
        return {"run_id": run.id, "checks": checks, "cleanup": "removed"}

    @staticmethod
    def _execute(sandbox: MacSandbox, step: DrillStep, run: WorkerRun) -> dict:
        action = DrillAction(step.action)
        if run.is_drill is not True or action != DrillAction.ASSERT:
            return {"action": action, "status": "blocked"}
        argv = (
            "/usr/bin/env",
            "AUTOLOOP_IS_DRILL=true",
            f"AUTOLOOP_RUN_ID={run.id}",
            f"AUTOLOOP_DRILL_CONTEXT={sandbox.cache / 'context.json'}",
            *step.argv,
        )
        try:
            output = sandbox.run(argv, timeout=step.timeout, worktree_write=True)
        except (OSError, ValueError, SandboxError, subprocess.SubprocessError):
            return {"action": action, "status": "execution_error"}
        return {
            "action": action,
            "status": "passed" if output.returncode == 0 else "failed",
            "returncode": output.returncode,
        }
