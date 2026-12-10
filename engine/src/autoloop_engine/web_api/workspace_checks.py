"""Run the task’s project checks against an exact workspace candidate."""

import fcntl
import json
import os
import platform
import re
import shutil
import stat
import subprocess
from concurrent.futures import Future, wait
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from time import monotonic
from uuid import uuid4
from xml.etree import ElementTree

from ..daemon.assertions import acceptance_checks, command_satisfied
from ..daemon.execution_mode import registered_checks, regression_commands
from ..db.ledger import _json, _timestamp
from ..live_test.readback import delivery_readback
from ..memory.signals import harness_failure
from ..merge.refinery import Refinery, suite_identity, tree_sha
from ..merge.worktree import WorktreeManager, _git
from ..onboarding.verification import project_verification
from ..planner.check_commands import (
    candidate_executable,
    command_program,
    local_command_path,
    project_argv,
    resolve_rule,
    validate_rule_runtimes,
)
from ..planner.delivery_contract import (
    automatic_policy_key,
    browser_contract_note,
    intent_for,
    missing_browser_contract,
    verification_profile,
    workspace_check_entry,
    workspace_contract,
    workspace_host_check,
    workspace_host_commands,
    workspace_host_revision,
)
from ..planner.write_scope import task_write_scope
from ..review_policy._scope import out_of_scope
from ..review_policy.policy import BaselineDriftEvidence, is_baseline_drift
from ..sandbox.macos import MacSandbox, SandboxError
from ..workspace_runs.retry import retry_at
from .host_check_process import cancel_check
from .host_check_process import run as run_host_check
from .verification_profiles import profile_key, verify_profile
from .workspace_conflict import changed_paths, resolution_valid
from .workspace_failure import command_failure_reason

_BUILDER_CHECK_WAIT_SECONDS = 30
_builder_checks = {}
_builder_checks_lock = Lock()


def integration_conflicts(job, spec_version, head):
    return [
        receipt for receipt in job.get("integration_conflicts", [])
        if (receipt["spec_version"], receipt["head"]) == (spec_version, head)
    ]


def integration_conflict_result(receipt, baseline):
    if baseline is None:
        wait = "暂无法读取当前集成基线，等待确认基线后复验"
    else:
        wait = "候选和集成基线与原回执一致，等待集成基线变化后复验"
    return {
        "status": "failed", "failure_kind": "integration", "head": receipt["head"],
        "evidence": receipt["evidence"], "integration_conflict": receipt,
        "reason": f"{receipt['reason']}。{wait}，沿用原验收回执（{receipt['baseline'][:12]}）",
        **({"baseline_drift": receipt["baseline_drift"]} if receipt.get("baseline_drift") else {}),
    }


def retained_integration_failure(conflicts, baseline, assertion_key=None):
    if conflicts and baseline is None:
        return integration_conflict_result(conflicts[-1], None)
    for receipt in conflicts:
        if receipt["baseline"] == baseline and (
            assertion_key is None or receipt.get("assertion_key", assertion_key) == assertion_key
        ):
            return integration_conflict_result(receipt, baseline)
    return None


def current_integration_base(task):
    try:
        manager = WorktreeManager(task["repo_path"], default_branch=task["default_branch"])
        return manager.verified_base()
    except (ValueError, OSError, subprocess.SubprocessError):
        return None


def integration_assertion_key(task):
    policy = workspace_contract(task, json.loads(task["policy_override_json"]), task["project_policy"])
    project = json.loads(task["project_policy"])
    profile = verification_profile(project, policy.get("verification_profile"))
    return suite_identity("workspace-integration", [
        task["spec_version"], json.loads(task["acceptance_criteria_json"]),
        registered_workspace_checks(task["project_policy"], task["id"], task["spec_version"]),
        project.get("panel_checks"), project.get("panel_check_rules"), project.get("panel_check_runtimes"), policy.get("observations"),
        workspace_check_entry(project, task["id"], task["spec_version"]).get("manual_checks"),
        workspace_check_entry(project, task["id"], task["spec_version"]).get("human_acceptance"),
        {key: profile.get(key) for key in ("command", "scenarios")} if profile else None,
    ])


def _merge_conflict(task, head, baseline, log_file, reason, *, merged_head=None, drift=None):
    receipt = {"spec_version": task["spec_version"], "head": head, "baseline": baseline,
               "merged_head": merged_head or head, "evidence": str(log_file), "reason": reason,
               "assertion_key": integration_assertion_key(task)}
    if drift:
        receipt["baseline_drift"] = drift
    return integration_conflict_result(receipt, baseline)


def registered_workspace_checks(project_policy, task_id, spec_version):
    project = json.loads(project_policy)
    return workspace_host_commands(project, workspace_check_entry(project, task_id, spec_version))


def workspace_check_revision(project_policy, task_id, spec_version):
    project = json.loads(project_policy)
    return workspace_host_revision(project, workspace_check_entry(project, task_id, spec_version))


def _registered_script(argv):
    if (len(argv) > 1 and os.path.isabs(argv[1])
            and (Path(argv[0]).name in {"node", "sh", "bash", "zsh", "ruby", "perl"}
                 or re.fullmatch(r"python(?:[23](?:\.\d+)*)?", Path(argv[0]).name))):
        return Path(argv[1])
    return None


def _workspace_host_environment(task, revision, commands):
    paths = set()
    plans = []
    search_path = _routine_check_env()["PATH"]
    policy = json.loads(task["project_policy"] if "project_policy" in task.keys() else task["policy_json"])
    repo = Path(task["repo_path"]) if "repo_path" in task.keys() else None
    if repo and repo.is_dir():
        search_path = _project_tool_path(repo, search_path)
    for bootstrap in ("node", "uv", "npm", "pnpm", "bun", "yarn", "initdb", "pg_ctl"):
        if path := shutil.which(bootstrap, path=search_path):
            paths.add(path)
    for argv in commands:
        if not argv:
            continue
        rule, command = _routine_binding(policy, argv)
        program, inline_path = command_program(command)
        bound_tool = policy.get("panel_check_rules", {}).get(
            "pytest" if program == "uv" else program
        )
        plans.append((rule, command))
        for executable in (command[0], program, bound_tool):
            if not executable:
                continue
            path = executable if os.path.isabs(executable) else shutil.which(
                executable, path=search_path if inline_path is None else inline_path
            )
            if path:
                paths.add(path)
        if script := _registered_script(command):
            paths.add(str(script))
        if runtime := policy.get("panel_check_runtimes", {}).get(rule):
            directory = Path.home() / ".local/share/autoloop/check-runtimes" / runtime
            paths.update(map(str, (directory, directory / "bin", directory / "prepare")))
        for arg in argv:
            if "=" in arg and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", arg.partition("=")[0]):
                value = Path(arg.partition("=")[2])
                if value.is_absolute() and (repo is None or not value.is_relative_to(repo)):
                    paths.add(str(value))
    signatures = {}
    for path in sorted(paths):
        try:
            st = os.stat(path)
            signatures[path] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        except OSError:
            signatures[path] = None
    return ["project-command-v6", task["project_id"], revision, platform.platform(), os.getuid(),
            search_path, os.environ.get("PYTHONPATH"), plans, signatures]


def candidate_check_environment(task, policy):
    project, entry, _ = _host_check_entry(task["project_policy"], task, policy)
    commands = workspace_host_commands(project, entry)
    name = policy.get("verification_profile") or entry.get("verification_profile")
    profile = verification_profile(project, name) if name else None
    if profile:
        commands = (*commands, profile["probe"], profile["command"])
    if not commands and not name:
        return None
    return suite_identity("workspace-command-environment", [
        profile_key(name, profile) if profile else None,
        _workspace_host_environment(task, project.get("verification_environment"), commands),
    ])


def _builder_receipt_key(task, head, tree, commands, revision, profile=None):
    environment_commands = (*commands, profile[1]["probe"], profile[1]["command"]) if profile else commands
    env = suite_identity("workspace-builder-host", _workspace_host_environment(task, revision, environment_commands))
    identity = [task["id"], task["spec_version"], head, commands]
    if profile:
        identity.append(profile_key(*profile))
    suite = suite_identity("workspace-builder", identity)
    return tree, env, suite


def _builder_check_state(ledger, key):
    lock_key = suite_identity("builder-check", key).split(":", 1)[1]
    return ledger.path.parent / "workspace-builder-checks" / lock_key


def builder_pass(ledger, key, *, db=None):
    receipt = ledger.verification_receipt(*key) if db is None else ledger._verification_receipt(db, *key)
    if receipt is None or not receipt.evidence_path:
        return None
    log = Path(receipt.evidence_path)
    if log.name != "checks.log" or log.parent.parent != _builder_check_state(ledger, key):
        return None
    try:
        info = log.stat()
        if stat.S_ISREG(info.st_mode) and info.st_size and log.resolve(strict=True) == log:
            return receipt
    except (OSError, RuntimeError):
        pass
    return None


def _host_check_entry(project_policy, task, policy):
    """The registered entry for this spec, or what the card's own criteria resolve to.

    An operator entry is always honoured as written. Only a spec with nothing
    registered falls back to the card's own acceptance commands, so a check that
    was never persisted cannot stop an agent from verifying its candidate.
    """
    project = json.loads(project_policy)
    registered = workspace_check_entry(project, task["id"], task["spec_version"])
    if registered and (not registered.get("automatic") or registered.get("policy_key") == automatic_policy_key(project)):
        return project, registered, True
    return project, workspace_host_check(task, policy, project), False


def _builder_pass_for_review(ledger, task, head, tree, commands):
    project, entry, _ = _host_check_entry(
        task["project_policy"], task, json.loads(task["policy_override_json"])
    )
    revision = workspace_host_revision(project, entry)
    if revision is None:
        return None
    profile = _builder_profile(task["project_policy"], task)
    return builder_pass(ledger, _builder_receipt_key(task, head, tree, commands, revision, profile))


def _builder_profile(project_policy, task):
    project, entry, _ = _host_check_entry(
        project_policy, task, json.loads(task["policy_override_json"])
    )
    if name := entry.get("verification_profile"):
        profile = verification_profile(project, name)
        if profile:
            return name, profile
    return None


def bound_workspace_run(db, thread, run):
    matches = db.execute(
        """SELECT t.*,p.repo_path,p.default_branch,p.policy_json
           FROM tasks t JOIN projects p ON p.id=t.project_id
           WHERE json_extract(t.policy_override_json,'$.workspace_run.thread')=?
             AND json_extract(t.policy_override_json,'$.workspace_run.run')=? LIMIT 2""",
        (thread, run),
    ).fetchall()
    if len(matches) > 1:
        raise ValueError("当前会话和运行未绑定唯一的执行中任务")
    return matches[0] if matches else None


def builder_candidate(task, job, worktree):
    if task["state"] not in ("InProgress", "WaitingHuman") or job["status"] not in ("running", "waiting"):
        raise ValueError("当前会话和运行未绑定唯一的执行中任务")
    policy = json.loads(task["policy_override_json"])
    project, entry, registered = _host_check_entry(task["policy_json"], task, policy)
    commands = workspace_host_commands(project, entry)
    profile = _builder_profile(task["policy_json"], task)
    if not commands and not profile:
        # Not an error: the run continues and the host verifies at session end.
        raise ValueError("本卡当前没有可由宿主执行的检查。执行不受影响，宿主会在会话结束后按原卡验收。")
    revision = workspace_host_revision(project, entry)
    if revision is None:
        if registered:
            raise ValueError("当前任务规格未启用通过回执复用或缺少宿主验收环境版本")
        revision = "workspace-builder-host-v1"
    bound = job.get("check_worktree")
    if not bound or Path(bound).resolve() != worktree:
        raise ValueError("目录与当前运行绑定的任务工作树不匹配")
    base = job.get("repair_head") or job.get("base")
    if not base:
        raise ValueError("当前运行缺少已绑定的启动基线")
    manager = WorktreeManager(task["repo_path"], default_branch=task["default_branch"])
    if (worktree == manager.repo or manager._common_dir(worktree) != manager.common_dir
            or Path(_git(worktree, "rev-parse", "--show-toplevel").stdout.strip()).resolve() != worktree
            or not any(Path(tree["worktree"]).resolve() == worktree and "prunable" not in tree
                       and tree.get("branch") not in manager.protected_refs for tree in manager._worktrees())):
        raise ValueError("绑定目录不是同仓已登记的独立任务工作树")
    head = _git(worktree, "rev-parse", "--verify", "HEAD").stdout.strip()
    if not manager.is_ancestor(base, head):
        raise ValueError("候选提交不属于本次运行的启动基线")
    if (_git(worktree, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none").stdout
            or _git(worktree, "rev-parse", "HEAD").stdout.strip() != head):
        raise ValueError("任务工作树有待提交改动或候选正在变化")
    key = _builder_receipt_key(task, head, tree_sha(manager.repo, head), commands, revision, profile)
    return manager, head, key, commands, profile


def _builder_check_context(ledger, thread, run, worktree):
    with closing(ledger._connect()) as db:
        task = bound_workspace_run(db, thread, run)
    if task is None:
        raise ValueError("当前会话和运行未绑定唯一的执行中任务")
    candidate = builder_candidate(task, json.loads(task["policy_override_json"])["workspace_run"], worktree)
    project, entry, _ = _host_check_entry(task["policy_json"], task, json.loads(task["policy_override_json"]))
    protected = workspace_host_commands(project, entry) if not entry.get("automatic") else ()
    criteria = json.loads(task["acceptance_criteria_json"])
    assertions = {tuple(c["argv"]): c["id"] for c in criteria
                  if c.get("method") == "command" and c.get("argv")}
    return (*candidate, project, protected, assertions, task["spec_version"])


def _record_check_event(ledger, thread, run, result, outcome, identity, *, spec_version=None):
    with ledger._write() as db:
        try:
            task = bound_workspace_run(db, thread, run)
        except ValueError:
            return  # Ambiguous identities cannot be attributed to a task.
        if task is None:
            return
        if spec_version is not None and spec_version != task["spec_version"]:
            return
        event_id = suite_identity("check-event", [task["id"], task["spec_version"], thread, run, identity, outcome])
        db.execute("""INSERT INTO workspace_check_events
            (id,task_id,spec_version,thread,run,check_id,candidate,outcome,reason,occurred_at,evidence)
            VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
            (event_id, task["id"], task["spec_version"], thread, run, result.get("check_id"),
             result.get("candidate"), outcome, result.get("reason"), _timestamp(ledger._clock()), result.get("evidence")))


def _run_builder_check(ledger, thread, run, worktree, manager, key, commands, profile, result, state, spec_version):
    with (state / "check.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _, _, current_key, _, _, project, protected, assertions, _ = _builder_check_context(ledger, thread, run, worktree)
        if current_key != key:
            return {**result, "reason": "候选或验收配置已更新，请重新读取当前候选"}
        if (receipt := builder_pass(ledger, key)) is not None:
            _record_check_event(ledger, thread, run, {**result, "evidence": receipt.evidence_path},
                                "passed", result["check_id"], spec_version=spec_version)
            return {**result, "status": "passed", "reused": True, "receipt": receipt.id}
        failure_file = state / "latest-failure.json"
        failures = 0
        if failure_file.exists():
            saved_failure = json.loads(failure_file.read_bytes())
            if saved_failure.get("check_id") == result["check_id"]:
                failures = saved_failure.get("failures", 0)
                retry_after = saved_failure.get("retry_after")
                if not retry_after or retry_after > _timestamp(ledger._clock()):
                    return {**result, **saved_failure}

        head = result["candidate"]
        stage = state / uuid4().hex
        stage.mkdir(mode=0o700)
        checkout = stage / "candidate"
        log_file = stage / "checks.log"
        started = monotonic()
        try:
            manager.create_review(checkout, head)
            labels = [assertions.get(argv) for argv in commands]
            failure = _run_workspace_commands(checkout, head, commands, log_file, labels,
                                              manager.repo, project, protected)
            if not failure and profile:
                name, settings = profile
                outcome = verify_profile(name, settings, checkout, log_file)
                if outcome["status"] != "done":
                    failure = outcome
                elif not _checkout_intact(checkout, head):
                    failure = {"reason": "验收命令更改了待验证的工作树"}
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            with log_file.open("ab") as log:
                log.write(f"builder check could not finish: {exc!r}\n".encode(errors="backslashreplace"))
            failure = {"failure_kind": "environment", "reason": "宿主无法准备或执行检查，详见运行记录"}
        finally:
            with manager.lock():
                manager._remove_temporary(checkout)
        if not failure:
            try:
                _, _, finished_key, *_ = _builder_check_context(ledger, thread, run, worktree)
            except ValueError:
                finished_key = None
            if finished_key != key:
                failure = {"failure_kind": "environment", "reason": "验收执行期间候选或环境已更新"}
        if failure:
            failure = {**failure, "status": "failed", "evidence": str(log_file),
                       "check_id": result["check_id"]}
            if failure.get("transient_retry"):
                failure["failures"] = failures + 1
                failure["retry_after"] = retry_at(ledger._clock(), failures + 1)
            pending = stage / "failure.json"
            pending.write_text(_json(failure), encoding="utf-8")
            completed = {**result, **failure}
            outcome = "waiting_environment" if failure.get("failure_kind") in ("environment", "harness_failure") else "check_failed"
            _record_check_event(ledger, thread, run, completed, outcome, stage.name, spec_version=spec_version)
            pending.replace(failure_file)
            return completed
        receipt = ledger.record_verification_pass(
            *key, monotonic() - started, evidence_path=str(log_file), refresh_evidence=True
        )
        _record_check_event(ledger, thread, run, {**result, "evidence": str(log_file)},
                            "passed", result["check_id"], spec_version=spec_version)
        return {**result, "status": "passed", "receipt": receipt.id}


def _schedule_builder_check(token, verify):
    with _builder_checks_lock:
        if token in _builder_checks:
            return _builder_checks[token], True
        future = Future()

        def worker():
            try:
                future.set_result(verify())
            except Exception as exc:
                future.set_exception(exc)
            finally:
                with _builder_checks_lock:
                    del _builder_checks[token]

        _builder_checks[token] = future
        try:
            Thread(target=worker, daemon=True, name="workspace-builder-check").start()
        except RuntimeError:
            del _builder_checks[token]
            raise
        return future, False


def check_workspace_builder(ledger, data):
    result = {"status": "unavailable", "reused": False, "receipt": None, "candidate": None}
    if (not isinstance(data, dict) or data.keys() != {"thread", "run", "worktree"}
            or any(not isinstance(value, str) or not value.strip() or "\0" in value for value in data.values())
            or not Path(data["worktree"]).is_absolute()):
        return {**result, "reason": "请求只接受非空的 thread、run 和工作树绝对路径 worktree"}
    try:
        worktree = Path(data["worktree"]).resolve()
        thread, run = data["thread"], data["run"]
        manager, head, key, commands, profile, _, _, _, spec_version = _builder_check_context(ledger, thread, run, worktree)
        result["candidate"] = head
        state = _builder_check_state(ledger, key)
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Failures belong to this bound run. A new run can retry an identical signature.
        check_id = suite_identity("builder-run", [state.name, thread, run]).split(":", 1)[1]
        result["check_id"] = check_id
        future, joined = _schedule_builder_check(
            (state, check_id),
            lambda: _run_builder_check(ledger, thread, run, worktree, manager, key, commands, profile,
                                       result, state, spec_version),
        )
        if not wait((future,), timeout=_BUILDER_CHECK_WAIT_SECONDS).done:
            return {
                **result, "status": "running",
                "reason": "宿主会继续执行原检查命令。请再次调用 autoloop_tasks(action=check) 接回同一次检查的结果，无需从 shell 重跑。",
            }
        completed = future.result()
        return {**completed, "reused": True} if joined and completed["status"] == "passed" else completed
    except ValueError as exc:
        refused = {**result, "reason": str(exc)}
        _record_check_event(ledger, data["thread"], data["run"], refused, "engine_refused", [result["candidate"], str(exc)])
        return refused
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        failed = {**result, "reason": "宿主无法读取任务工作树或准备隔离检查"}
        if result.get("check_id"):
            evidence = state / "host-error.log"
            with suppress(OSError), evidence.open("ab") as log:
                log.write(f"{exc!r}\n".encode(errors="backslashreplace"))
                failed["evidence"] = str(evidence)
        _record_check_event(ledger, data["thread"], data["run"], failed, "waiting_environment", result.get("check_id"))
        return failed


def _review_task(ledger, task_id):
    with closing(ledger._connect()) as db:
        return db.execute(
            """SELECT t.*, p.repo_path, p.default_branch, p.slug AS project_slug, p.policy_json AS project_policy
               FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.id=?""",
            (task_id,),
        ).fetchone()


def _checkout_intact(checkout, head):
    return (_git(checkout, "rev-parse", "HEAD").stdout.strip() == head
            and not _git(checkout, "status", "--porcelain", "--untracked-files=all",
                         "--ignore-submodules=none").stdout)


def _routine_check_env():
    names = ("HOME", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "SYSTEMROOT")
    env = {name: os.environ[name] for name in names if name in os.environ}
    home = Path.home()
    standard = (home / ".local/bin", home / ".bun/bin", home / ".volta/bin",
                home / ".local/share/mise/shims", Path("/opt/homebrew/bin"), Path("/usr/local/bin"))
    paths = dict.fromkeys(path for path in (*os.get_exec_path(), *map(str, standard)) if os.path.isabs(path))
    env["PATH"] = os.pathsep.join(paths)
    return env


def _routine_binding(project, argv):
    if command := resolve_rule(project, argv):
        key = "pytest" if command[1:3] == ("run", "--no-project") else "vp"
        return key, command
    for check in project.get("panel_checks", ()):
        if os.path.isabs(argv[0]) and check.get("runtime_rule") and tuple(check["argv"]) == tuple(argv):
            return check["runtime_rule"], tuple(argv)
    return None, argv


def _rule_runtime(project, key):
    versions = project.get("panel_check_runtimes", {})
    rules = project.get("panel_check_rules", {})
    validate_rule_runtimes(versions, rules)
    if key not in versions:
        return None
    directory = Path.home() / ".local/share/autoloop/check-runtimes" / versions[key]
    if directory.resolve(strict=True) != directory or not directory.is_dir():
        raise SandboxError("登记的宿主检查工具包不可用")
    return directory


def _host_tool_directories(root, cache):
    # Expose executable directories, not the service environment or the user's home.
    result = []
    for item in _project_tool_path(root, _routine_check_env()["PATH"]).split(os.pathsep):
        path = Path(item).resolve()
        if (not path.is_dir() or path in result or Path.home().resolve().is_relative_to(path)
                or root.is_relative_to(path) or path.is_relative_to(root)
                or cache.is_relative_to(path) or path.is_relative_to(cache)):
            continue
        result.append(path)
    return tuple(result)


def _run_candidate_script(checkout, argv, timeout, *, project_rule=None, project=None, launcher=None, log=None):
    root = Path(checkout).resolve(strict=True)
    executable = launcher or (Path(argv[0]).resolve(strict=True) if project_rule else
                              candidate_executable(root, argv[0]))
    with TemporaryDirectory(prefix="autoloop-check-") as cache:
        runtime = _rule_runtime(project or {}, project_rule) if project_rule else None
        readable = (executable,) if project_rule else ()
        if project_rule and (script := _registered_script(argv)):
            readable += (script.resolve(strict=True),)
            framework = Path("/Library/Frameworks/Python.framework/Versions")
            install = executable.parent.parent
            if install.parent == framework and re.fullmatch(r"3\.\d+", install.name):
                readable += (install / "Python", install / "Resources/Python.app",
                             install / "lib" / ("python" + install.name))
        bins = (runtime / "bin",) if runtime and (runtime / "bin").is_dir() else ()
        if bins and not bins[0].resolve(strict=True).is_relative_to(runtime):
            raise SandboxError("检查工具包的 bin 目录超出登记范围")
        if not project_rule:
            bins = _host_tool_directories(root, Path(cache).resolve())
            # Node installed by nvm keeps CLI entrypoints under the sibling lib directory.
            nvm = (Path(os.environ.get("NVM_DIR", Path.home() / ".nvm")) / "versions/node").resolve()
            readable += tuple(path.parent / "lib" for path in bins
                              if path.parent.parent == nvm and (path.parent / "lib").is_dir())
        sandbox = MacSandbox(root, Path(cache), runtime_read=(*readable, runtime) if runtime else readable,
                             executable_dirs=bins, child_signals=bool(project_rule))
        if platform.system() == "Linux":
            from ..sandbox.srt import select_sandbox
            sandbox = select_sandbox(sandbox, client_scope="workspace-check", settings={"strict_network": True}).backend
        if runtime:
            prepare = runtime / "prepare"
            if prepare.resolve(strict=True) != prepare or not prepare.is_file():
                raise SandboxError("登记的检查环境缺少准备入口")
            setup = sandbox.run((str(prepare), str(runtime)), timeout=timeout, cancel=cancel_check.get(),
                                worktree_write=True)
            if setup.returncode:
                raise SandboxError("离线检查环境准备失败：" + setup.stderr.decode(errors="replace")[-2000:])
        command = (str(executable), *argv[1:])
        if _is_pytest_command(argv):
            deadline = monotonic() + timeout
            report = Path(cache).resolve() / "result.xml"
            result = sandbox.run((*command, f"--junitxml={report}"), timeout=timeout,
                                 cancel=cancel_check.get(), worktree_write=bool(project_rule))
            def collect(args):
                return sandbox.run(args, timeout=max(0.01, deadline - monotonic()), cancel=cancel_check.get(),
                                   worktree_write=bool(project_rule))

            return _validate_pytest_result(command, result, report, log, collect)
        return sandbox.run(command, timeout=timeout, cancel=cancel_check.get(),
                           worktree_write=bool(project_rule))


def _project_tool_path(root, path):
    # Services can start under a different Node version than the project.
    for pin in (root / ".nvmrc", root / ".node-version"):
        if not pin.is_file() or pin.is_symlink():
            continue
        version = pin.read_text().strip().removeprefix("v")
        if not re.fullmatch(r"\d+(?:\.\d+){0,2}", version):
            break
        parts = tuple(map(int, version.split(".")))
        installed = Path(os.environ.get("NVM_DIR", Path.home() / ".nvm")) / "versions/node"
        choices = []
        for executable in installed.glob("v*/bin/node"):
            name = executable.parents[1].name
            if re.fullmatch(r"v\d+\.\d+\.\d+", name):
                number = tuple(map(int, name[1:].split(".")))
                if number[:len(parts)] == parts:
                    choices.append((number, executable.parent))
        if choices:
            path = os.pathsep.join((str(max(choices)[1]), path))
        break
    return local_command_path(root, path)


def _shell_package_manager(argv, root):
    """Identify shell-wrapped project scripts without changing the original shell argv."""
    if (len(argv) != 3 or argv[0] not in ("sh", "bash", "/bin/sh", "/bin/bash")
            or argv[1] not in ("-c", "-lc") or "\n" in argv[2]):
        return None
    # Only unambiguous invocations of scripts declared by the project qualify.
    # Substitution, redirection, arbitrary shell code and builtins stay isolated.
    segments = [re.fullmatch(r"\s*(npm|pnpm|yarn|bun)\s+(?:run\s+)?([\w:.-]+)\s*", step)
                for step in argv[2].split("&&")]
    if not all(segments):
        return None
    manifest = root / "package.json"
    if not manifest.is_file() or manifest.is_symlink():
        return None
    try:
        data = json.loads(manifest.read_text())
    except (ValueError, UnicodeError):
        return None
    scripts = data.get("scripts") if isinstance(data, dict) else None
    if not isinstance(scripts, dict):
        return None
    manager = segments[0][1]
    if all(step[1] == manager and not step[2].startswith("-") and step[2] in scripts
           for step in segments):
        return manager
    return None


def _prepare_project_runtime(root, command, program, env, search_path, timeout, *, use_project_python):
    name = Path(program).name
    venv = root / ".venv" / "bin"
    project_python = Path(program).absolute().is_relative_to(venv) if Path(program).is_absolute() else (
        program.startswith(".venv/bin/") or program.startswith("./.venv/bin/")
    )
    # Let uv run consume its exact extras and options. Direct uses of the project
    # interpreter need the locked environment prepared before the first invocation.
    bare_python = (use_project_python and (root / "uv.lock").is_file()
                   and program in {"python", "python3", "pytest", "py.test"})
    project_python = project_python or bare_python
    launcher = venv / program if bare_python else root / program
    if project_python and not launcher.exists() and (root / "uv.lock").is_file():
        uv = candidate_executable(root, "uv", search_path=env["PATH"])
        setup = run_host_check((str(uv), "sync", "--frozen", "--all-extras"),
                               cwd=root, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        if setup.returncode:
            raise SandboxError("项目锁定环境准备失败：" + setup.stderr.decode(errors="replace")[-2000:])

    manager = next(((tool, flags) for lock, tool, flags in (
        ("pnpm-lock.yaml", "pnpm", ("install", "--frozen-lockfile")),
        ("bun.lock", "bun", ("install", "--frozen-lockfile")),
        ("bun.lockb", "bun", ("install", "--frozen-lockfile")),
        ("package-lock.json", "npm", ("ci",)),
        ("yarn.lock", "yarn", ("install", "--immutable" if (root / ".yarnrc.yml").is_file()
                              else "--frozen-lockfile")),
        ("npm-shrinkwrap.json", "npm", ("ci",)),
    ) if (root / lock).is_file()), None)
    arguments = command[command.index(program) + 1:]
    if manager and not (root / "node_modules").is_dir() and (
        name in ("npm", "pnpm", "bun", "yarn", "vp") and arguments
        and arguments[0] not in ("install", "ci", "--version", "-v")
        or program.startswith(("node_modules/.bin/", "./node_modules/.bin/", str(root / "node_modules/.bin") + "/"))
        or name == program and program not in {"uv", "python", "python3", "pytest", "py.test"}
        and shutil.which(program, path=search_path) is None
    ):
        tool = candidate_executable(root, manager[0], search_path=env["PATH"])
        setup = run_host_check((str(tool), *manager[1]), cwd=root, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        if setup.returncode:
            raise SandboxError("项目锁定依赖准备失败：" + setup.stderr.decode(errors="replace")[-2000:])

    return project_python


def _project_command(argv, checkout, timeout, *, project=None, repo=None, trusted=False, log=None):
    project = project or {}
    argv = tuple(argv)
    rule, command = _routine_binding(project, argv)
    if rule:
        return _run_candidate_script(checkout, command, timeout, project_rule=rule, project=project, log=log)

    root = Path(checkout).resolve(strict=True)
    env = _routine_check_env()
    env["PATH"] = _project_tool_path(root, env["PATH"])
    command = project_argv(argv, root, repo)
    program, inline_path = command_program(command)
    search_path = env["PATH"] if inline_path is None else os.pathsep.join(
        str(root / part) for part in inline_path.split(os.pathsep)
    )
    name = Path(program).name
    if name == program and not shutil.which(program, path=search_path):
        tools = project.get("panel_check_rules", {})
        if bound_tool := tools.get("pytest" if name == "uv" else name):
            index = command.index(program)
            command = (*command[:index], bound_tool, *command[index + 1:])
            program = bound_tool
    manager = _shell_package_manager(command, root)
    if manager:
        _prepare_project_runtime(root, (manager, "run"), manager, env, search_path, timeout,
                                 use_project_python=False)
    project_python = _prepare_project_runtime(root, command, program, env, search_path, timeout,
                                              use_project_python=inline_path is None)
    executable = candidate_executable(root, program, search_path=search_path)
    if not trusted and not manager:
        dependency_tool = any(executable.is_relative_to(root / directory)
                              for directory in (".venv", "node_modules"))
        if not project_python and not dependency_tool and executable.resolve().is_relative_to(root):
            if program == command[0]:
                return _run_candidate_script(root, command, timeout, log=log)
            index = command.index(program)
            bound = (*command[:index], str(executable), *command[index + 1:])
            launcher = candidate_executable(root, command[0], search_path=env["PATH"])
            return _run_candidate_script(root, bound, timeout, launcher=launcher, log=log)
        if not project_python and executable.resolve().parent in (Path("/usr/bin"), Path("/bin")):
            launcher = candidate_executable(root, command[0], search_path=env["PATH"])
            return _run_candidate_script(root, command, timeout, launcher=launcher, log=log)

    if log is not None:
        log.write((_json({"executed_argv": command, "tool": str(executable)}) + "\n").encode())
        if name in {"uv", "node", "npm", "pnpm", "bun", "yarn", "git"} or re.fullmatch(r"python[\d.]*", name):
            _log_version(log, (str(executable),), root, env, timeout)
        log.flush()

    if not _is_pytest_command(command):
        return run_host_check(command, cwd=root, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)

    result = _run_project_pytest(command, root, env, timeout, log)
    if log is not None:
        venv = root / ".venv" / "bin"
        if name == "uv":
            if (venv / "python").is_file():
                _log_version(log, (str(venv / "python"),), root, env, timeout)
            if (venv / "pytest").is_file():
                _log_version(log, (str(venv / "pytest"),), root, env, timeout)
        elif name.startswith("python"):
            _log_version(log, (str(executable), "-m", "pytest"), root, env, timeout)
    return result


def _log_version(log, argv, root, env, timeout):
    with suppress(OSError, subprocess.SubprocessError):
        version = run_host_check((*argv, "--version"), cwd=root, env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=min(5, timeout))
        if version.returncode == 0:
            log.write(version.stdout[:512])


def _is_pytest_command(command):
    program, _ = command_program(command)
    name = Path(program).name
    return (name in {"pytest", "py.test"}
            or name.startswith("python") and "-m" in command and "pytest" in command
            or name == "uv" and "run" in command and any(arg in {"pytest", "py.test"} for arg in command))


def _run_project_pytest(command, root, env, timeout, log):
    with TemporaryDirectory(prefix="autoloop-pytest-report-") as report_dir:
        deadline = monotonic() + timeout
        report = Path(report_dir) / "result.xml"
        env = {**env, "PYTEST_ADDOPTS": f"--junitxml={report}"}
        result = run_host_check(command, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        def collect(args):
            return run_host_check(args, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=max(0.01, deadline - monotonic()))

        return _validate_pytest_result(command, result, report, log, collect)


def _validate_pytest_result(command, result, report, log, collect):
    missing = b"\npytest evidence missing: no valid JUnit report.\n"
    if not report.is_file():
        return subprocess.CompletedProcess(command, result.returncode or 5, result.stdout,
                                           result.stderr + missing)
    try:
        cases = list(ElementTree.parse(report).iter("testcase"))
    except ElementTree.ParseError as exc:
        if log is not None:
            log.write(f"pytest report could not be read: {exc}\n".encode())
        return subprocess.CompletedProcess(command, result.returncode or 5, result.stdout,
                                           result.stderr + missing)
    counts = dict.fromkeys(("passed", "skipped", "failed", "errors"), 0)
    for case in cases:
        outcome = next((key for element, key in (
            ("failure", "failed"), ("error", "errors"), ("skipped", "skipped")
        ) if case.find(element) is not None), "passed")
        counts[outcome] += 1
    fixture_errors = [element for case in cases if (element := case.find("error")) is not None]
    database_start = any(re.search(
        r"(?:Command .*\b(?:pg_ctl|initdb)\b.*(?:returned non-zero|not found)|"
        r"Real PostgreSQL binaries required)", error.get("message", "") + "\n" + (error.text or "")
    ) for error in fixture_errors)
    if log is not None:
        record = {"pytest": counts, "collected": len(cases), "exit": result.returncode}
        if "-k" in command:
            record["selected"] = [case.attrib["name"] for case in cases]
        log.write((_json(record) + "\n").encode())
    if database_start:
        return subprocess.CompletedProcess(
            command, result.returncode or 1, result.stdout,
            result.stderr + b"\nCandidate verification dependency service unavailable (PostgreSQL fixture startup).\n",
        )
    selector = command[command.index("-k") + 1] if "-k" in command and command[-1] != "-k" else ""
    if result.returncode == 0 and re.fullmatch(r"[\w]+(?:\s+or\s+[\w]+)+|[A-Z]+\d+", selector):
        # Each named branch of an acceptance command needs evidence. Pytest -k
        # also matches inherited markers, for which JUnit alone has no metadata.
        passed = [case for case in cases if not any(case.find(tag) is not None
                  for tag in ("skipped", "error", "failure"))]
        nodes = {(case.get("classname", ""), case.get("name", "")) for case in passed}
        unverified = []
        for term in dict.fromkeys(selector.split()[::2]):
            if re.fullmatch(r"[A-Z]+\d+", term):
                if not any(term in re.findall(r"\b[A-Z]+\d+\b", name) for _, name in nodes):
                    unverified.append(term)
                continue
            if any(term.casefold() in name.casefold() for _, name in nodes):
                continue
            index = command.index("-k") + 1
            probe = collect((*command[:index], term, *command[index + 1:], "--collect-only", "--verbosity=-1"))
            matched = set()
            for line in probe.stdout.decode(errors="replace").splitlines():
                path, sep, rest = line.strip().partition("::")
                if sep and path.endswith(".py"):
                    *classes, name = rest.split("::")
                    matched.add((".".join((path[:-3].replace("/", "."), *classes)), name))
            if probe.returncode or not matched.intersection(nodes):
                unverified.append(term)
        if unverified:
            return subprocess.CompletedProcess(
                command, 5, result.stdout,
                result.stderr + ("\npytest evidence missing: " + ", ".join(sorted(unverified)) + "\n").encode(),
            )
    if result.returncode == 0 and not counts["passed"]:
        return subprocess.CompletedProcess(command, 5, result.stdout,
                                           result.stderr + b"\nNo pytest cases executed.\n")
    return result


def _workspace_command(argv, checkout, log, timeout, project=None, repo=None, protected=()):
    trusted = tuple(argv) in protected or any(
        tuple(argv) == tuple(check["argv"]) for check in (project or {}).get("panel_checks", ())
    )
    result = _project_command(argv, checkout, timeout, project=project, repo=repo, trusted=trusted, log=log)
    log.write(result.stdout)
    log.write(result.stderr)
    log.write(f"\nexit={result.returncode}\n".encode())
    return result.returncode


def _run_workspace_commands(checkout, head, commands, log_file, labels=(), repo=None, project=None, protected=(),
                            *, timeout=300):
    with log_file.open("ab") as log:
        log.write(f"candidate {head}\n".encode())
        for index, argv in enumerate(commands):
            log.write((_json(argv) + "\n").encode())
            log.flush()
            offset = log.tell()
            try:
                code = _workspace_command(argv, checkout, log, timeout, project, repo, protected)
            except (OSError, SandboxError, subprocess.TimeoutExpired) as exc:
                if isinstance(exc, subprocess.TimeoutExpired):
                    log.write(exc.stdout or b"")
                    log.write(exc.stderr or b"")
                log.write(str(exc).encode())
                failure = {"failure_kind": "environment", "reason": "宿主验收命令未能完成，详见运行记录",
                           "transient_retry": isinstance(exc, subprocess.TimeoutExpired),
                           "failed_command": tuple(argv)}
                if isinstance(exc, subprocess.TimeoutExpired) and (exc.stdout or exc.stderr):
                    failure["next_command_timeout"] = min(timeout * 2, 1200)
                return failure
            if code:
                log.flush()
                reason = command_failure_reason(log_file, code, offset=offset)
                if code := harness_failure({"reason": reason}):
                    if code == "dependency_service_unavailable":
                        return {"failure_kind": "environment", "reason": reason, "transient_retry": True,
                                "harness_code": code, "failed_command": tuple(argv)}
                    return {"failure_kind": "harness_failure", "harness_code": code, "reason": reason}
                if reason.startswith("验收结果未覆盖"):
                    return {"failure_kind": "evidence", "reason": reason, "failed_command": tuple(argv)}
                if labels and labels[index]:
                    return {"failure_kind": "business", "reason": "候选未通过原卡断言：" + labels[index],
                            "failed_command": tuple(argv), "failed_assertion": labels[index]}
                return {"failure_kind": "business" if reason.startswith("验收未通过") else "evidence",
                        "reason": reason}
    if not _checkout_intact(checkout, head):
        return {"reason": "验收命令更改了待验证的工作树"}
    return None


def import_assertions(repo, sources):
    """Check blob identity and executable bit on the reviewed and integrated trees."""
    groups = {}
    for path, commit in sources.items():
        groups.setdefault(commit, []).append(path)
    git_cli = shutil.which("git")
    if not git_cli:
        raise ValueError("无法调用 Git 核对原始材料")
    commands = []
    for commit, paths in groups.items():
        entries = _git(repo, "--literal-pathspecs", "ls-tree", "-rz", commit, "--", *paths, check=False)
        if entries.returncode:
            raise ValueError("找不到原始提交：" + commit)
        blobs = {entry.split("\t", 1)[1] for entry in entries.stdout.split("\0")
                 if entry.startswith(("100644 blob ", "100755 blob "))}
        missing = set(paths) - blobs
        if missing:
            raise ValueError("原始提交缺少常规文件：" + "、".join(sorted(missing)[:4]))
        commands.append((git_cli, "--literal-pathspecs", "diff", "--quiet", "--no-ext-diff",
                         "--no-textconv", "--ignore-submodules=none", commit, "HEAD", "--", *paths))
    return tuple(commands)


_EXTERNAL_MARKER_RE = re.compile(r"外部阻塞\s*[｜|:：]|(?:外部)?人工门控\s*[｜|:：]|【(?:外部)?人工门控")
_UNRESOLVED_DELIVERY_RE = re.compile(
    r"未执行\s*(?:AutoLoop\s*)?交回"
    r"|未取得(?:宿主)?(?:通过|验收)回执"
    r"|(?:尚未|仍未|还未)(?:完成)?验收"
    r"|(?:仍|依然|继续)(?:受阻|阻塞|待签认|待财务签认|待开通|待法务|待补齐)"
    r"|真实(?:业务验收|联调).{0,16}(?:仍待|待完成|未完成|受阻)"
    r"|\b(?:still blocked|awaiting human sign-off|not accepted|cannot complete acceptance)\b",
    re.IGNORECASE,
)


_EXTERNAL_GATE = "外部人工门控任务，不参与自动接单"


def _external_gate(task, policy):
    title = (task["title"] or "").strip()
    body = "\n".join(filter(None, (task["raw_request"], task["description"])))
    return (
        task["archetype"] in ("human", "manual_gate", "external_blocker")
        or policy.get("manual_gate")
        or policy.get("external_blocker")
        or _EXTERNAL_MARKER_RE.search(title)
        or _EXTERNAL_MARKER_RE.search(body)
    )


def backfill_pickup_lanes(db, project_id=None):
    rows = db.execute("""
        SELECT * FROM tasks WHERE state<>'Cancelled' AND (? IS NULL OR project_id=?)
        AND json_extract(policy_override_json,'$.inbox.tracking_only') IS NOT 1
        AND coalesce(json_extract(policy_override_json,'$.lane'),'')
            NOT IN ('run_queue','external_wait','roadmap')
    """, (project_id, project_id)).fetchall()
    for task in rows:
        policy = json.loads(task["policy_override_json"])
        if _external_gate(task, policy):
            lane = "external_wait"
        elif task["state"] in ("Todo", "Ready") and not policy.get("deferred_scope"):
            lane = "run_queue"
        else:
            lane = "roadmap"
        db.execute("UPDATE tasks SET policy_override_json=json_set(policy_override_json,'$.lane',?) WHERE id=?",
                   (lane, task["id"]))


def pickup_issue(policy):
    lane = policy.get("lane")
    if lane == "run_queue":
        return None
    return _EXTERNAL_GATE if lane == "external_wait" else "任务不在自动接单跑道"


def external_human_gate_issue(task, policy):
    if policy.get("allow_auto_pickup") is True or policy.get("human_gate_cleared") is True:
        return None
    is_external = (policy["lane"] == "external_wait" if "lane" in policy else _external_gate(task, policy))
    return _EXTERNAL_GATE if is_external else None


def delivery_reports_unresolved_blocker(message):
    if not isinstance(message, dict):
        return False
    text = "\n".join(
        part
        for key in ("preview", "text")
        if isinstance(part := message.get(key), str) and part.strip()
    )
    return bool(text and _UNRESOLVED_DELIVERY_RE.search(text))


def _code_review(ledger, task, job, head, commands, *, has_profile=False, scenarios=()):
    from ..daemon.local import LocalHost
    from .manual_acceptance import human_gate
    from .workspace_evidence import verify_workspace_evidence

    repo = Path(task["repo_path"])
    criteria = json.loads(task["acceptance_criteria_json"])
    policy = workspace_contract(task, json.loads(task["policy_override_json"]), task["project_policy"])
    resolution = job.get("conflict_resolution", {})
    base = resolution["baseline"] if resolution and head != resolution["head"] else job["base"]
    changed = changed_paths(repo, base, head)
    scope = task_write_scope(task, policy)
    if job.get("planned") and scope is None:
        scope = ()
    if scope is not None and (outside := out_of_scope(changed, scope)):
        return (), {
            "status": "review", "failure_kind": "write_scope", "scope_outside": outside,
            "scope_changed_paths": changed,
            "reason": "候选超出已声明的修改范围，已保留原候选：" + "、".join(outside[:5]),
        }

    observed = policy.get("observations", [])
    if observed:
        results = verify_workspace_evidence(
            observed, job.get("observed", []), thread=job["thread"], run=job["run"]
        )
        if not results["passed"]:
            missing = [r["id"] for r in results["assertions"] if not r["passed"]]
            return (), {
                "status": "review",
                "reason": "原卡业务观察未通过：" + "、".join(missing),
                "observations": results["assertions"],
            }

    scoped_observations = {item["id"] for item in observed}
    weak = [
        c["id"]
        for c in criteria
        if c.get("method") == "inspect"
        and c.get("operator") == "exists"
        and c.get("use_case")
        and c["id"] not in scoped_observations
    ]
    if weak and not commands and not has_profile:
        return (), {
            "status": "review",
            "reason": "文件存在不能证明原卡的业务结果：" + "、".join(weak),
        }

    panel = regression_commands(task["project_policy"], changed) if changed else ()
    project_suite = project_verification(task["project_slug"], task["repo_path"]) if changed else None
    trusted = (
        tuple(argv for _, argv in registered_checks(task["project_policy"])) + commands
    )
    project = json.loads(task["project_policy"])
    entry = workspace_check_entry(project, task["id"], task["spec_version"])
    human = entry.get("human_acceptance", {})
    human_ids = set(human.get("criteria", []))
    checks, missing = acceptance_checks(
        task["acceptance_criteria_json"], trusted, project=project,
        manual_checks=entry.get("manual_checks"), covered=scoped_observations | set(scenarios) | human_ids,
    )
    if missing:
        return (), {
            "status": "review",
            "reason": "尚无可执行的原卡验收：" + "、".join(missing),
        }
    if human and (pending := human_gate(ledger, task, job, head, human, criteria)):
        return (), pending
    if external_human_gate_issue(task, policy) and not human:
        return (), {
            "status": "review",
            "failure_kind": "evidence",
            "reason": "外部人工门控任务须经人工确认验收，已保留候选，不能自动结单",
        }
    bound = {c.argv for c in checks if c.method == "command"}
    commands = tuple(command for command in (*commands, *panel) if command not in bound)
    wrapped = [
        c
        for c in checks
        if not (c.method == "command" and c.operator == "exit_code" and c.expected == 0)
    ]
    commands += tuple(c.argv for c in checks if c not in wrapped)
    labels = {c.argv: c.id for c in checks if c not in wrapped}
    workers = ()
    if wrapped:
        state = ledger.path.parent
        config = state / "native-runner.json"
        settings = json.loads(config.read_text()) if config.is_file() else {}
        host = LocalHost(state, ledger, settings, task["project_id"])
        workers = host.protected_assertions(wrapped)
        labels.update((argv, c.id) for argv, c in zip(workers, wrapped, strict=True))
        commands += workers
    message = job.get("pending_delivery", {}).get("message") or job.get("message") or {}
    business_checks = bool(commands or observed or has_profile)
    handoff = job.get("handoff") or {}
    bound_handoff = (
        handoff.get("candidate") == head
        and handoff.get("spec_version") == task["spec_version"]
    )
    if not business_checks and not bound_handoff and delivery_reports_unresolved_blocker(message):
        return (), {
            "status": "review",
            "failure_kind": "evidence",
            "reason": "会话最终答复声明仍有阻塞或未完成验收，已保留候选等待人工确认",
        }
    if project_suite:
        commands += (project_suite["command"],)
    if not commands and not business_checks:
        if not changed:
            return (), {
                "status": "review",
                "reason": "任务工作树相对启动基线没有代码改动",
            }
        if (
            not job.get("run")
            or not message.get("id")
            or not (message.get("preview") or "").strip()
        ):
            return (), {
                "status": "review",
                "reason": "缺少本次运行的最终交付答复，候选已保留",
            }
        reason = "已合入集成分支，原卡未指定业务验收"
    elif business_checks:
        reason = "已按原卡及适用项目断言验收，候选已合入集成分支"
    else:
        reason = "项目回归命令已通过，候选已合入集成分支"
    # Refinery can advance concurrently. Check ancestry in the actual final merge tree.
    git = shutil.which("git")
    structural = (git, "merge-base", "--is-ancestor", head, "HEAD")
    commands = tuple(dict.fromkeys((*commands, structural)))
    return commands, {
        "check_labels": [labels.get(argv) for argv in commands],
        "protected_commands": (*workers, structural),
        "reason": reason,
        "thread": job.get("thread"),
        "run": job.get("run"),
        "message": message,
        "business_checks": business_checks,
    }


def promoted_workspace_result(ledger, task, job, head):
    """Restore delivery after Refinery committed and the broker stopped before writing back."""
    head = head or job.get("head")
    with closing(ledger._connect()) as db:
        row = db.execute("""SELECT m.commit_sha AS integration, v.artifact_path AS evidence, v.summary
            FROM evidences m JOIN evidences v ON v.id=json_extract(m.summary,'$.review_evidence_id')
            WHERE m.task_id=? AND m.spec_version=? AND m.kind='refinery' AND m.passed=1
              AND v.task_id=m.task_id AND v.spec_version=m.spec_version AND v.passed=1
              AND v.kind='independent_review' AND json_extract(v.summary,'$.source')='workspace_host'
              AND json_extract(v.summary,'$.thread')=? AND json_extract(v.summary,'$.run')=?
              AND json_extract(v.summary,'$.builder_head')=?
            ORDER BY m.rowid DESC LIMIT 1""",
            (task["id"], task["spec_version"], job.get("thread"), job.get("run"), head)).fetchone()
    if row:
        manager = WorktreeManager(task["repo_path"], default_branch=task["default_branch"])
        if manager.is_ancestor(row["integration"], manager.verified_base()):
            return {"status": "done", "head": head, "integration": row["integration"],
                    "evidence": row["evidence"], "reason": "已读回原候选的独立验收和合流回执",
                    "business_checks": json.loads(row["summary"]).get("business_checks", False)}
    return {"status": "review", "head": head, "failure_kind": "evidence",
            "reason": "未找到当前规格与候选在当前集成分支上的正式合流回执"}


def verify_workspace_candidate(ledger, task_id, head, version, *, evidence=None):
    task = _review_task(ledger, task_id)
    if task["state"] != "InReview" or task["version"] != version:
        return {"status": "review", "reason": "任务已更新，请读取当前执行状态", "head": head}
    policy = workspace_contract(task, json.loads(task["policy_override_json"]), task["project_policy"])
    project = json.loads(task["project_policy"])
    _, entry, _ = _host_check_entry(task["project_policy"], task, policy)
    builder_commands = workspace_host_commands(project, entry)
    commands = builder_commands
    job = policy.get("workspace_run", {})
    timeout = job.get("command_recovery", {}).get("timeout_seconds", 300)
    detail = {"reason": "宿主验收已通过，候选已合入集成分支"}
    live = delivery_readback(ledger, task, job, head)
    if "status" in live:
        return {**live, "head": head}
    if missing_browser_contract(policy):
        return {"status": "review", "failure_kind": "evidence", "head": head,
                "missing_browser_contract": True, "reason": browser_contract_note(task, policy)}
    resolution = job.get("conflict_resolution")
    if resolution and not (job.get("recheck_head") == head == resolution["head"]):
        if not resolution_valid(Path(task["repo_path"]), head, resolution):
            return {
                "status": "failed", "failure_kind": "integration",
                "reason": "接续提交未保留原候选和指定基线，或修改超出冲突文件。原候选及回执已保留。",
                "head": resolution["head"], "resolution_candidate": head,
                "integration_conflict": resolution["original_conflict"],
                "evidence": resolution["evidence"],
            }
    conflicts = integration_conflicts(job, task["spec_version"], head)
    integration_base = current_integration_base(task) if conflicts else None
    if failure := retained_integration_failure(conflicts, integration_base, integration_assertion_key(task)):
        return failure
    profile_name = policy.get("verification_profile") or entry.get("verification_profile")
    profile = verification_profile(task["project_policy"], profile_name) if profile_name else None
    if (revised_key := job.get("recheck_profile_key")) and (
        not profile or profile_key(profile_name, profile) != revised_key
    ):
        return {"status": "failed", "failure_kind": "business", "head": head,
                "reason": "已登记的复验配置再次变更，保留原业务失败及回执"}
    if profile_name and not profile:
        return {"status": "failed", "failure_kind": "environment", "command_failure": True,
                "head": head, "reason": f"原卡验收配置 {profile_name} 暂不可用，等待恢复后复验"}
    mode = policy.get("execution_mode", "implementation")
    regression = mode == "regression"
    regression_report = regression and head == job.get("base") and not profile
    report_only = bool(profile and intent_for(task, policy) == "verify")
    if job.get("base") and not report_only and (
        mode == "implementation" or (regression and json.loads(task["acceptance_criteria_json"]))
    ):
        commands, detail = _code_review(ledger, task, job, head, commands, has_profile=bool(profile),
                                        scenarios=profile["scenarios"] if profile else ())
        if "status" in detail:
            return {**detail, "head": head}
    detail.update(live)
    if regression and job.get("base") and not profile:
        commands += regression_commands(task["project_policy"])
        if suite := project_verification(task["project_slug"], task["repo_path"]):
            commands += (suite["command"],)
        commands = tuple(dict.fromkeys(commands))
        if detail.get("check_labels"):
            detail["check_labels"].extend([None] * (len(commands) - len(detail["check_labels"])))
    protected_commands = detail.pop("protected_commands", ())
    trusted_commands = (*protected_commands, *(builder_commands if not entry.get("automatic") else ()))
    if policy.get("execution_mode") == "import":
        sources = policy.get("builder_sources", {})
        if not sources:
            return {"status":"failed", "reason":"缺少导入任务的原始 Git 清单", "head":head}
        if set(changed_paths(Path(task["repo_path"]), job["base"], head)) - sources.keys():
            return {"status":"review", "reason":"候选包含导入清单之外的改动，已保留候选提交", "head":head}
        if not commands and any(c.get("method") != "inspect" for c in json.loads(task["acceptance_criteria_json"])):
            return {"status":"review","reason":"导入任务还有文件比对之外的验收条件","head":head}
        protected_commands = import_assertions(Path(task["repo_path"]), sources)
        commands += protected_commands
        trusted_commands += protected_commands
    labels = detail.pop("check_labels", [])
    if not commands and not profile:
        return {"status": "review", "failure_kind": "evidence", "reason": "候选已提交，等待该任务的验收回执", "head": head}
    manager = WorktreeManager(task["repo_path"], default_branch=task["default_branch"])
    baseline = job["base"] if report_only or regression_report else integration_base or manager.verified_base()
    resolution_base = resolution["baseline"] if resolution and head != resolution["head"] else None
    if resolution_base and not manager.is_ancestor(resolution_base, baseline):
        return integration_conflict_result(resolution["original_conflict"], None) | {
            "reason": "集成基线已回退，已保留原候选和回执，可在当前基线上复验原候选",
        }
    head = manager.resolve_commit(head)
    stage = ledger.path.parent / "workspace-reviews" / uuid4().hex
    stage.mkdir(mode=0o700, parents=True)
    log_file = stage / "checks.log"
    if evidence is not None:
        evidence["evidence"] = str(log_file)
    checkout = stage / "review"
    log_file.touch()
    try:
        manager.create_review(checkout, baseline)
        error = {"status": "failed", "head": head, "evidence": str(log_file)}
        review_head = job["base"] if report_only else head
        merged = _git(checkout, "merge", "--no-ff", "--no-gpg-sign", "--no-edit", review_head, check=False)
        if merged.returncode:
            unmerged = _git(checkout, "ls-files", "--unmerged", check=False)
            log_file.write_bytes((merged.stdout + merged.stderr + unmerged.stdout + unmerged.stderr)
                                 .encode("utf-8", errors="surrogateescape"))
            if not report_only and unmerged.returncode == 0 and unmerged.stdout:
                return _merge_conflict(task, head, baseline, log_file, "候选与集成基线存在合并冲突")
            return {**error, "failure_kind": "integration", "reason": "宿主无法完成候选合并，详见运行记录"}
        reviewed = _git(checkout, "rev-parse", "HEAD").stdout.strip()
        tree = tree_sha(checkout, reviewed)
        profile_result = {}
        if profile:
            key = profile_key(profile_name, profile)
            profile_environment = suite_identity("preview-environment", [
                task_id, task["spec_version"], head,
                _workspace_host_environment(task, key, [profile["probe"], profile["command"]]),
            ])
            if ((job.get("profile_key"), job.get("reviewed_tree")) == (key, tree)
                    and job.get("failure_kind") == "business"
                    and job.get("profile_environment", profile_environment) == profile_environment):
                return {**error, "failure_kind": "business", "reason": job["reason"], "evidence": job["evidence"],
                        "outcome": job["outcome"], "profile_key": key, "reviewed_tree": tree,
                        **({"profile_environment": job["profile_environment"]} if "profile_environment" in job else {})}
            reusable = profile.get("reuse_pass") is True
            cached = ledger.verification_receipt(tree, profile_environment, key) if reusable else None
            started = monotonic()
            profile_result = verify_profile(profile_name, profile, checkout, log_file, cached=cached)
            profile_result["profile_environment"] = profile_environment
            if (_git(checkout, "rev-parse", "HEAD").stdout.strip() != reviewed
                    or _git(checkout, "status", "--porcelain", "--untracked-files=all").stdout):
                return {**error, "failure_kind": "evidence", "reason": "验收命令更改了待验证的工作树"}
            if reusable and profile_result["status"] == "done" and not profile_result.get("receipt"):
                proof = ledger.record_verification_pass(
                    tree, profile_environment, key, monotonic() - started, evidence_path=profile_result["evidence"]
                )
                profile_result["receipt"] = proof.id
            profile_result["reviewed_tree"] = tree
            if report_only and profile_result.get("outcome", {}).get("status") in ("passed", "failed"):
                return {**error, **profile_result, "status": "done", "failure_kind": None,
                        "reason": "已交付逐项验证结果，" + profile_result["reason"]}
            if profile_result["status"] != "done":
                if profile_result.get("failure_kind") == "environment":
                    profile_result.update(command_failure=True, transient_retry=True)
                if policy.get("deliverable") == "browser" and profile_result.get("failure_kind") in ("evidence", "environment"):
                    return {**error, **profile_result, "status": "review", "browser_unverified": True}
                return {**error, **profile_result}
            detail["outcome"] = profile_result["outcome"]
        suite = suite_identity("refinery", commands)
        def command_environment():
            current = _review_task(ledger, task_id)
            current_project = json.loads(current["project_policy"])
            return suite_identity("workspace-host", [
                task_id, current["spec_version"], head, _workspace_host_environment(
                    current, current_project.get("verification_environment"), commands
                ),
            ])

        env = command_environment()
        receipt = ledger.verification_receipt(tree, env, suite)
        if receipt and (not receipt.evidence_path or not Path(receipt.evidence_path).is_file()):
            receipt = None
        builder_receipt_id = None
        if receipt is None:
            started = monotonic()
            remaining, remaining_labels = commands, labels
            covered = (set(builder_commands) & set(commands)) - set(protected_commands)
            passed = _builder_pass_for_review(ledger, task, head, tree, builder_commands) if covered else None
            if covered and not passed and resolution:
                passed = _builder_pass_for_review(ledger, task, resolution["head"], tree, builder_commands)
            if passed:
                if _checkout_intact(checkout, reviewed):
                    builder_receipt_id = passed.id
                    with log_file.open("ab") as log:
                        log.write(f"builder_receipt_id {builder_receipt_id}\n".encode())
                    remaining = tuple(argv for argv in commands if argv not in covered)
                    if labels:
                        remaining_labels = tuple(label for argv, label in zip(commands, labels, strict=True)
                                                 if argv not in covered)
            if failure := _run_workspace_commands(
                checkout, reviewed, remaining, log_file, remaining_labels, manager.repo, project,
                trusted_commands, **({"timeout": timeout} if timeout != 300 else {}),
            ):
                with log_file.open("ab") as log:
                    log.write(("\n" + failure["reason"] + "\n").encode())
                failed_command = failure.pop("failed_command", None)
                assertion = failure.get("failed_assertion")
                dispatched = job.get("base")
                if (assertion and failed_command in builder_commands and dispatched and dispatched != baseline
                        and failed_command not in protected_commands and _checkout_intact(checkout, reviewed)):
                    original = _builder_pass_for_review(
                        ledger, task, head, tree_sha(manager.repo, head), builder_commands
                    )
                    drift = BaselineDriftEvidence(
                        dispatched, baseline, manager.is_ancestor(dispatched, baseline),
                        original is not None, original is not None, True, (assertion,),
                    )
                    if is_baseline_drift(drift):
                        return _merge_conflict(
                            task, head, baseline, log_file, "原候选通过出发基线的验收，集成基线更新后同一断言失败",
                            merged_head=reviewed,
                            drift={"dispatch_base": dispatched, "integration_head": baseline,
                                   "builder_receipt": original.id, "failed_assertions": [assertion]},
                        )
                return {**error, **failure, **({"command_failure": True}
                                              if failure.get("failure_kind") == "environment" else {})}
            if command_environment() != env:
                return {**error, "failure_kind": "environment", "transient_retry": True,
                        "command_failure": True, "reason": "独立验收期间环境已更新，需复验同一候选"}
            receipt = ledger.record_verification_pass(tree, env, suite, monotonic() - started,
                                                       evidence_path=str(log_file), refresh_evidence=True)
        receipt_source = {"builder_receipt_id": builder_receipt_id} if builder_receipt_id else {}
        evidence = "workspace-review-" + stage.name
        with ledger._write() as db:
            current = db.execute("SELECT state,version FROM tasks WHERE id=?", (task_id,)).fetchone()
            if current["state"] != "InReview" or current["version"] != version:
                return {"status": "review", "reason": "任务在验收期间更新，候选已保留", "head": head}
            db.execute("""INSERT INTO evidences
                (id,task_id,spec_version,kind,commit_sha,passed,artifact_path,summary)
                VALUES(?,?,?,'independent_review',?,1,?,?)""",
                (evidence, task_id, task["spec_version"], reviewed, receipt.evidence_path,
                 _json({"source": "workspace_host", "builder_head": head, "tree": tree, "receipt": receipt.id,
                        "environment": env, "suite": suite,
                        "thread": job.get("thread"), "run": job.get("run"), **detail, **receipt_source})))
        if regression_report:
            return {"status": "done", "head": head, "evidence": receipt.evidence_path,
                    "business_checks": bool(builder_commands or json.loads(task["acceptance_criteria_json"])),
                    "reason": "宿主已在独立检出中运行原卡回归命令"}
        # A changed integration tree must execute the original argv, with the same
        # outcome classification the independent checkout used.
        final_failure = {}
        offsets = {}

        def final_check(argv, worktree, log, timeout):
            if command_environment() != env:
                final_failure.update(failure_kind="environment", transient_retry=True,
                                     reason="合流前验收环境已更新，需复验同一候选")
                return 1
            offsets[argv] = log.tell()
            try:
                return _workspace_command(argv, worktree, log, timeout, project, manager.repo, trusted_commands)
            except (OSError, SandboxError, subprocess.TimeoutExpired) as exc:
                final_failure.update(failure_kind="environment", transient_retry=True,
                                     reason="合流宿主命令未能完成，详见运行记录")
                log.write(f"\n{exc!r}\n".encode(errors="backslashreplace"))
                return 1

        def final_suite(_worktree, _base, _head, _candidate):
            if command_environment() != env:
                final_failure.update(failure_kind="environment", transient_retry=True,
                                     reason="合流前验收环境已更新，需复验同一候选")
                raise OSError(final_failure["reason"])
            return commands, suite, (None,) * len(commands)

        result = Refinery(ledger, manager, ledger.path.parent / "merge", run_assertion=final_check).merge(
            task_id, expected_version=version, head_commit=reviewed, review_evidence_id=evidence,
            assertions=commands, timeout=timeout, env_fingerprint=env, candidate_suite=final_suite,
            required_tree=tree if profile or live else None,
            **({"required_base_ancestor": resolution_base} if resolution_base else {}))
        if result.status == "baseline_rewound":
            return integration_conflict_result(resolution["original_conflict"], None) | {
                "reason": "集成基线已回退，已保留原候选和回执，可在当前基线上复验原候选",
            }
        if result.status != "promoted":
            # After a rewind, the reviewed commit can contain old integration changes
            # that are absent from both the original candidate and the new baseline.
            if result.status == "conflict" and manager.is_ancestor(baseline, result.verified_base):
                return {**profile_result, **_merge_conflict(
                    task, head, result.verified_base, result.log_path, "候选在最终集成时发生合并冲突",
                    merged_head=result.head_commit)}
            failure = {**error, **profile_result, "status": "failed", "evidence": str(result.log_path)}
            if final_failure:
                return {**failure, **final_failure, "command_failure": True}
            if result.status == "assertion_failed" and result.failed_index is not None:
                index = result.failed_index
                argv = commands[index]
                reason = command_failure_reason(result.log_path, 1, offset=offsets.get(argv, 0))
                if harness_failure({"reason": reason}) == "dependency_service_unavailable":
                    return {**failure, "failure_kind": "environment", "transient_retry": True,
                            "command_failure": True, "reason": reason}
                if reason.startswith("验收结果未覆盖") or harness_failure({"reason": reason}):
                    return {**failure, "failure_kind": "evidence", "reason": reason}
                if labels and (assertion := labels[index]):
                    return {**failure, "failure_kind": "business", "failed_assertion": assertion,
                            "reason": "最终集成候选未通过原卡断言：" + assertion}
            if result.status in ("cas_failed", "baseline_diverged", "profile_tree_changed", "integration_checked_out"):
                return {**failure, "failure_kind": "environment", "transient_retry": True, "command_failure": True,
                        "reason": f"合流环境暂时无法写入（{result.status}），已保留原候选"}
            return {**error, **profile_result, "status": "failed", "failure_kind": "integration", "reason": f"候选集成未通过（{result.status}）", "evidence": str(result.log_path)}
        return {**profile_result, "status": "done", "head": head, "integration": result.candidate_sha,
                "evidence": receipt.evidence_path, **detail}
    except BaseException as exc:
        with suppress(OSError), log_file.open("ab") as log:
            log.write(f"\nreview_error {exc!r}\n".encode("utf-8", errors="backslashreplace"))
        raise
    finally:
        try:
            with manager.lock():
                manager._remove_temporary(checkout)
        except (OSError, subprocess.SubprocessError) as exc:
            with suppress(OSError), log_file.open("ab") as log:
                log.write(f"\nworktree_cleanup_failed {exc!r}\n".encode("utf-8", errors="backslashreplace"))


@contextmanager
def _readback_directory(task, job, stage):
    if not job.get("integration_check"):
        yield Path(task["repo_path"])
        return
    manager = WorktreeManager(task["repo_path"], default_branch=task["default_branch"])
    tree = manager.create_review(stage / "integrated", job["base"])
    try:
        yield tree
    finally:
        with manager.lock():
            _git(manager.repo, "worktree", "remove", "--force", "--", str(tree))


def verify_registered_readback(ledger, task_id, job, criteria):
    """Run the task's trusted read-only worker against the current business state."""
    if not ledger:
        return None
    task = _review_task(ledger, task_id)
    if not task:
        return None
    stored = json.loads(task["policy_override_json"]).get("workspace_run", {})
    if (task["state"] != "InReview" or (stored.get("thread"), stored.get("run")) !=
            (job.get("thread"), job.get("run")) or not stored.get("run")):
        return {"status":"review","reason":"当前运行已变更，未执行宿主业务回读"}

    from ..planner.validator import Criterion, criterion_executable

    project = json.loads(task["project_policy"])
    entry = workspace_check_entry(project, task_id, task["spec_version"])
    scoped = workspace_host_commands(project, entry) if not entry.get("automatic") else ()
    if any(c.get("method") != "command" for c in criteria):
        return None
    checks = [Criterion.model_validate_json(json.dumps(c)) for c in criteria]
    if not scoped and not checks:
        return None
    unknown = [c.id for c in checks if not criterion_executable(c)]
    if unknown:
        return {"status": "review", "reason": "原卡的回读命令格式无效：" + "、".join(unknown)}
    commands = dict.fromkeys((*scoped, *(tuple(c.argv) for c in checks)))
    trusted = {*scoped, *(argv for _, argv in registered_checks(task["project_policy"]))}
    stage = ledger.path.parent / "workspace-reviews" / uuid4().hex
    stage.mkdir(mode=0o700, parents=True)
    log_file = stage / "checks.log"
    results = []
    snapshot_job = job
    if not job.get("integration_check") and any(
        argv not in trusted or _routine_binding(project, argv)[0] for argv in commands
    ):
        repo = Path(task["repo_path"])
        snapshot_job = {**job, "integration_check": True,
                        "base": job.get("base") or _git(repo, "rev-parse", "HEAD").stdout.strip()}
    with _readback_directory(task, snapshot_job, stage) as tree, log_file.open("wb") as log:
        for index, argv in enumerate(commands):
            bound = [c for c in checks if c.argv == argv]
            log.write((_json(argv)+"\n").encode())
            log.flush()
            try:
                result = _project_command(argv, tree, 300, project=project, repo=task["repo_path"],
                                          trusted=argv in trusted, log=log)
                log.write(result.stderr)
            except (OSError, SandboxError, subprocess.TimeoutExpired) as exc:
                log.write(str(exc).encode())
                return {"status":"failed","reason":"宿主回读命令未能完成","evidence":str(log_file)}
            log.write(result.stdout)
            log.write(f"\nexit={result.returncode}\n".encode())
            for c in bound:
                passed = command_satisfied(c, result.returncode, result.stdout)
                results.append({"id":c.id,"passed":passed,"exit":result.returncode})
            if not bound:
                results.append({"id":f"registered-{index+1}","passed":result.returncode == 0,"exit":result.returncode})
        if snapshot_job.get("integration_check") and not _checkout_intact(tree, snapshot_job["base"]):
            return {"status": "review", "reason": "整合验收修改了受验树", "evidence": str(log_file)}
    failed = [r["id"] for r in results if not r["passed"]]
    return {"status":"failed" if failed else "done",
            "reason":"宿主业务回读未通过："+"、".join(failed) if failed else "已按原卡命令核对当前业务结果",
            "evidence":str(log_file),"checks":results,"thread":job["thread"],"run":job["run"]}
