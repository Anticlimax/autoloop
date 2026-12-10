"""Resolve a completed T3 run against its card and preserve its actual output."""

import json
import shutil
import stat
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from ..daemon.assertions import _target, execute_check
from ..daemon.execution_mode import regression_commands
from ..daemon.local import private
from ..live_test.readback import delivery_readback, requires_live
from ..merge.worktree import WorktreeManager, _git
from ..onboarding.verification import project_verification
from ..planner.delivery_contract import (
    browser_contract_note,
    missing_browser_contract,
    workspace_contract,
)
from ..planner.validator import Criterion
from ..sandbox.macos import MacSandbox


def _candidate(repo, tree, base, task, default_branch, *, seal=True):
    manager = WorktreeManager(repo, default_branch=default_branch)
    if tree == repo or WorktreeManager._common_dir(tree) != manager.common_dir:
        raise ValueError("回传目录与本次项目的独立工作树不匹配")
    if (
        Path(_git(tree, "rev-parse", "--show-toplevel").stdout.strip()).resolve()
        != tree
    ):
        raise ValueError("回传路径未指向工作树根目录")
    branch = _git(tree, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip()
    if not any(Path(entry["worktree"]).resolve() == tree and "prunable" not in entry
               for entry in manager._worktrees()):
        raise ValueError("回传目录不是已登记的独立任务工作树")
    if branch in manager.protected_refs or not manager.is_ancestor(
        base, _git(tree, "rev-parse", "HEAD").stdout.strip()
    ):
        raise ValueError("任务工作树已切换到其他基线")
    if seal and _git(tree, "status", "--porcelain", "--untracked-files=normal").stdout:
        # This worktree belongs exclusively to the completed T3 task.
        _git(tree, "add", "-A", "--", ".")
        if _git(tree, "diff", "--cached", "--quiet", check=False).returncode == 1:
            _git(
                tree,
                "-c",
                "user.name=AutoLoop",
                "-c",
                "user.email=autoloop@localhost",
                "commit",
                "-m",
                "AutoLoop task " + task,
            )
    return _git(tree, "rev-parse", "HEAD").stdout.strip()


def terminal_candidate(row, job, worktree):
    """Inspect the original terminated attempt without changing its worktree."""
    base = job.get("repair_head") or job.get("base")
    if not base:
        return None, False
    bound = job.get("check_worktree") or job.get("resume_worktree")
    if not (bound or worktree):
        raise ValueError("终止的原运行未返回工作树")
    tree = Path(worktree or bound).resolve(strict=True)
    if bound and Path(bound).resolve() != tree:
        raise ValueError("回传目录与本次运行绑定的任务工作树不匹配")
    head = _candidate(Path(row["repo_path"]).resolve(strict=True), tree, base, row["id"],
                      row["default_branch"], seal=False)
    dirty = bool(_git(tree, "status", "--porcelain", "--untracked-files=all",
                      "--ignore-submodules=none").stdout)
    return (head if head != job["base"] else None), dirty


def _inspect_files(tree, criteria):
    checks = [Criterion.model_validate_json(json.dumps(item)) for item in criteria]
    if not checks or any(check.method != "inspect" for check in checks):
        return None
    with TemporaryDirectory() as cache:
        sandbox = MacSandbox(tree, Path(cache))
        return [
            {
                "id": check.id,
                "target": check.target,
                "passed": execute_check(check, sandbox),
            }
            for check in checks
        ]


def _save_artifacts(state, tree, row, data, head, criteria):
    targets = sorted({
        tuple(_target(check["target"])) for check in criteria
        if check["operator"] != "exists" or check["expected"] is True
    })
    if not targets:
        return {}
    spec_version = row["spec_version"] if "spec_version" in row.keys() else 1
    identity = json.dumps([row["id"], spec_version, data["thread"], data["run"], head])
    root = private(state / "artifacts")
    destination = root / sha256(identity.encode()).hexdigest()

    def validate_entries(directory, names):
        for name in names:
            mode = Path(directory, name).lstat().st_mode
            if name.casefold() == ".git" or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise ValueError("交付产物只能包含普通文件和目录")
        return ()

    def verify(snapshot):
        if snapshot.is_symlink() or not all(item["passed"] for item in _inspect_files(snapshot, criteria)):
            raise ValueError("独立产物目录中的文件未通过原卡断言")

    if not destination.exists():
        with TemporaryDirectory(prefix=".staging-", dir=root) as temporary:
            snapshot = Path(temporary) / "output"
            snapshot.mkdir(mode=0o700)
            for parts in targets:
                if not parts:
                    raise ValueError("交付文件必须使用工作树内的相对路径")
                source = tree.joinpath(*parts)
                target = snapshot.joinpath(*parts)
                if target.exists():  # A parent directory was already copied.
                    continue
                if source.resolve(strict=True) != source:
                    raise ValueError("交付文件路径不能经过符号链接")
                target.parent.mkdir(parents=True, exist_ok=True)
                validate_entries(source.parent, [source.name])
                if source.is_dir():
                    shutil.copytree(source, target, ignore=validate_entries, symlinks=True)
                else:
                    shutil.copy2(source, target, follow_symlinks=False)
            verify(snapshot)
            try:
                snapshot.rename(destination)
            except OSError:
                if not destination.is_dir():
                    raise
    verify(destination)
    return {"artifact_dir": str(destination), "artifacts": ["/".join(parts) for parts in targets]}


def finish_delivery(ledger, row, job, data, *, evidence=None):
    policy = workspace_contract(row, json.loads(row["policy_override_json"]),
                                row["project_policy"] if "project_policy" in row.keys() else {})
    criteria = json.loads(row["acceptance_criteria_json"])
    delivery = data.get("delivery") or {}
    kind = policy.get("deliverable")
    mode = policy.get("execution_mode")
    project_policy = row["project_policy"] if "project_policy" in row.keys() else {}
    seal_live_worktree = bool(delivery.get("worktree") and job.get("base") and
                              requires_live(row["id"], policy, project_policy))
    message = delivery.get("message")
    if evidence is None:
        evidence = {}
    if (
        isinstance(message, dict)
        and message.get("id")
        and (message.get("preview") or "").strip()
    ):
        evidence["message"] = message
    if not seal_live_worktree:
        live = delivery_readback(ledger, row, job, None)
        if "status" in live:
            return {**evidence, **live}
        evidence.update(live)
        if (live and kind == "readback" and not criteria and not policy.get("observations")
                and mode not in ("import", "regression")):
            return {"status": "done", "reason": "宿主已独立核对真实业务回执", **evidence}
    if policy.get("verification_profile") and not job.get("base"):
        return {"status": "failed", "failure_kind": "environment", "reason": "验收需要已绑定的项目基线", **evidence}
    if mode == "import" and not job.get("base"):
        return {"status": "failed", "reason": "导入需要能读取指定源提交的 Git 仓库", **evidence}
    readback_task = kind in ("readback", "browser", "computer", "text") or (
        not kind and criteria and all(c.get("method") == "command" for c in criteria)
        and not json.loads(row["write_scope_json"] or "[]")
        and (not job.get("base") or not delivery.get("worktree"))
    )
    browser_candidate = kind == "browser" and job.get("base") and delivery.get("worktree")
    if readback_task and not browser_candidate and mode != "import" and not policy.get("verification_profile") and not seal_live_worktree:
        from .workspace_checks import verify_registered_readback
        command_result = verify_registered_readback(ledger, row["id"], job, criteria)
        if command_result is not None:
            if command_result["status"] != "done":
                return {**evidence, **command_result}
            if kind == "text" and "message" not in evidence:
                return {**command_result, "status":"failed", "reason":"缺少本次会话的交付正文"}
            if policy.get("observations"):
                from .workspace_evidence import verify_workspace_evidence
                observed = verify_workspace_evidence(policy["observations"], job.get("observed", []),
                                                     thread=data["thread"], run=data["run"])
                evidence["observations"] = observed["assertions"]
                if not observed["passed"]:
                    return {**command_result, **evidence, "status":"review", "reason":"原卡还有未通过的观察项"}
            return {**evidence, **command_result}
    if mode not in ("regression", "import") and kind == "text" and not criteria and not seal_live_worktree:
        if "message" in evidence:
            return {"status": "done", "reason": "本次会话已交付最终答复", **evidence}
        return {"status": "failed", "reason": "会话已结束，但本次运行没有最终答复"}

    repo = Path(row["repo_path"]).resolve(strict=True)
    tree = repo
    head = None
    if job.get("base"):
        if not delivery.get("worktree"):
            return {
                "status": "review",
                "reason": "未取得任务工作树，无法核对交付文件",
                **evidence,
            }
        tree = Path(delivery["worktree"]).resolve(strict=True)
        bound = job.get("check_worktree") or job.get("resume_worktree")
        if bound and Path(bound).resolve() != tree:
            raise ValueError("回传目录与本次运行绑定的任务工作树不匹配")
        head = _candidate(repo, tree, job.get("repair_head") or job["base"], row["id"],
                          row["default_branch"] if "default_branch" in row.keys() else "main")
        evidence.update(head=head, worktree=str(tree))
    if seal_live_worktree:
        live = delivery_readback(ledger, row, job, head)
        if "status" in live:
            return {**evidence, **live}
        evidence.update(live)

    from .workspace_checks import _review_task, registered_workspace_checks
    review = _review_task(ledger, row["id"]) if ledger and mode == "regression" else None
    host_regression = review and (
        project_verification(review["project_slug"], review["repo_path"]) or regression_commands(review["project_policy"])
        or registered_workspace_checks(review["project_policy"], row["id"], row["spec_version"])
    )
    if mode == "regression" and not host_regression and not policy.get("verification_profile") and not criteria and not policy.get("observations") and head == job.get("base"):
        commands = delivery.get("commands", [])
        evidence["commands"] = commands
        if not commands or "message" not in evidence:
            return {"status":"review", "reason":"未取得本次回归的命令记录及结果答复", **evidence}
        failed = [str(item.get("command", ""))[:120] for item in commands
                  if item.get("status") == "failed" or item.get("exit_code") not in (None, 0)]
        if failed:
            return {"status":"review", "failure_kind": "evidence",
                    "reason":"会话记录包含失败命令，等待原卡场景证据：" + "、".join(failed[:3]), **evidence}
        return {"status":"review", "failure_kind": "evidence",
                "reason":"已保留会话回归记录，等待登记宿主独立复验命令", **evidence}
    if kind in ("browser", "computer", "readback") and not policy.get("verification_profile"):
        from .workspace_evidence import verify_workspace_evidence

        observations = policy.get("observations", [])
        if missing_browser_contract(policy):
            return {"status": "review", "failure_kind": "evidence", "missing_browser_contract": True,
                    "reason": browser_contract_note(row, policy), **evidence}
        if not observations:
            if (kind == "readback" and not criteria and head == job.get("base")
                    and evidence.get("live_readback_receipt") and mode not in ("import", "regression")):
                return {"status": "done", "reason": "宿主已独立核对真实业务回执", **evidence}
            return {
                "status": "review",
                "reason": "缺少对应的原始业务验收断言",
                **evidence,
            }
        result = verify_workspace_evidence(
            observations,
            job.get("observed", []),
            thread=data["thread"],
            run=data["run"],
        )
        evidence["observations"] = result["assertions"]
        if not result["passed"]:
            return {
                "status": "review",
                "reason": "实际工具回执未满足原卡业务断言",
                **evidence,
            }
        if mode != "import" and not criteria and (not head or head == job["base"]):
            return {
                "status": "done",
                "reason": "已按原卡断言核对真实工具回执",
                **evidence,
            }

    artifact_only = kind == "file" and mode != "import" and not any(
        c.get("operator") == "exists" and c.get("use_case") for c in criteria)
    if not policy.get("verification_profile") and criteria and (artifact_only or not head or mode == "import"):
        results = _inspect_files(tree, criteria)
        if results is not None:
            evidence["assertions"] = results
            failed = [item["id"] for item in results if not item["passed"]]
            if failed:
                return {
                    "status": "failed",
                    "reason": "文件验收未通过：" + "、".join(failed),
                    **evidence,
                }
            if artifact_only:
                if ledger is not None:
                    evidence.update(_save_artifacts(ledger.path.parent, tree, row, data, head, criteria))
                return {
                    "status": "done",
                    "reason": "交付文件已按原卡断言回读",
                    **evidence,
                }
    if (
        mode not in ("import", "regression")
        and not policy.get("verification_profile")
        and not kind
        and not criteria
        and not policy.get("observations")
        and not json.loads(row["write_scope_json"] or "[]")
        and (not head or head == job.get("base"))
        and evidence.get("message")
    ):
        return {
            "status": "done",
            "reason": "已交付会话最终答复；卡片未指定独立验收条件",
            **evidence,
        }
    if not head:
        return {
            "status": "review",
            "reason": "会话已结束，尚缺对应交付物的可核验回执",
            **evidence,
        }
    from .workspace_checks import verify_workspace_candidate

    result = verify_workspace_candidate(ledger, row["id"], head, row["version"], evidence=evidence)
    return {**evidence, **result}
