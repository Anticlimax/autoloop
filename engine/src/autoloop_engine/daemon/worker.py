"""Run protected assertions for independent workspace host verification."""

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from ..dispatch.conflict_gate import read_paths
from ..merge.worktree import _git
from ..planner.validator import Criterion
from ..sandbox.macos import MacSandbox
from ..sandbox.scanner import SecretScanner
from ..sandbox.srt import select_sandbox
from .assertions import assertion_argv, command_satisfied, execute_check
from .local import assert_runtime
from .service import verification_pytest_partition


class WorkerReplyInvalid(ValueError):
    pass


class BuilderNeedsInput(ValueError):
    pass


def _reply(events: tuple[dict, ...]) -> dict:
    for event in reversed(events):
        if event.get("type") == "result":
            text = event.get("result")
        elif event.get("method") == "item/completed":
            item = event["params"]["item"]
            text = item.get("text") if item.get("type") == "agentMessage" else None
        else:
            continue
        if isinstance(text, str):
            try:
                value = json.loads(text)
            except json.JSONDecodeError:
                raise WorkerReplyInvalid("worker final message is not JSON") from None
            if isinstance(value, dict):
                return value
            break
    raise WorkerReplyInvalid("worker did not provide a structured final result")


def _review_git_evidence(tree, task, launch, policy):
    baseline = policy.get("builder_base", launch["base_commit"])
    candidate = launch["base_commit"]
    evidence = {
        "baseline_commit": baseline,
        "candidate_commit": candidate,
        "integration_pending_review": True,
        "scoped_diff": None,
    }
    scope = read_paths(json.loads(task["write_scope_json"]))
    if scope:
        diff = _git(
            tree, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
            "--no-color", "--no-renames", "--unified=3", baseline, candidate, "--", *scope,
        ).stdout
        encoded = diff.encode()
        if len(encoded) <= 16_384:
            SecretScanner().check(encoded)
            evidence["scoped_diff"] = diff
    return evidence


def _builder_files(reply, source_files):
    if set(reply) != {"files", "source_paths"} or not isinstance(reply["files"], list) or not isinstance(reply["source_paths"], list):
        raise WorkerReplyInvalid("invalid builder response fields")
    files = {}
    for entry in reply["files"]:
        if (not isinstance(entry, dict) or set(entry) != {"path", "contents"}
                or not all(isinstance(value, str) for value in entry.values())
                or entry["path"] in files):
            raise WorkerReplyInvalid("invalid or duplicate file in builder response")
        files[entry["path"]] = entry["contents"]
    for path in reply["source_paths"]:
        if not isinstance(path, str) or path not in source_files or path in files:
            raise WorkerReplyInvalid("invalid or duplicate reference selection")
        files[path] = source_files[path]
    if not files:
        raise BuilderNeedsInput("builder produced no scoped changes")
    return {"files": files}


def _execute_verification(check: Criterion, sandbox: MacSandbox) -> bool | None:
    if check.method != "command":
        return execute_check(check, sandbox)
    result = sandbox.run(assertion_argv(check.argv, sandbox), timeout=60)
    scanner = SecretScanner()
    stdout = scanner.check(result.stdout)
    scanner.check(result.stderr)
    if verification_pytest_partition(check):
        if result.returncode == 5:
            return None
        if result.returncode not in (0, 1):
            raise RuntimeError("pytest verification did not finish normally")
        return result.returncode == 0
    if check.operator == "exit_code" and result.returncode == check.expected:
        return True
    if result.returncode < 0 or result.returncode in (126, 127):
        raise RuntimeError("assertion command did not finish normally")
    if check.operator == "exit_code" or result.returncode:
        return False
    text = stdout.decode()
    return (
        check.expected in text
        if check.operator == "contains"
        else text == check.expected
    )


def _assertion_sandbox(settings, tree, cache, repo, state, *, client_scope):
    sandbox = assert_runtime(settings, tree, cache, repo, state)
    if sys.platform == "linux":
        return select_sandbox(
            sandbox, client_scope=client_scope, settings={"strict_network": True}
        ).backend
    return sandbox


def _assertion(path: Path, index: int) -> int:
    config = json.loads(path.read_text())
    check = Criterion.model_validate_json(json.dumps(config["checks"][index]))
    if check.method == "command" and "workspace_project" in config:
        from ..web_api.workspace_checks import _project_command

        project = config["workspace_project"]
        trusted = any(check.argv == tuple(item["argv"]) for item in project.get("panel_checks", ()))
        result = _project_command(check.argv, Path.cwd(), 300, project=project, repo=config["repo"],
                                  trusted=trusted, log=sys.stdout.buffer)
        scanner = SecretScanner()
        stdout = scanner.check(result.stdout)
        stderr = scanner.check(result.stderr)
        sys.stdout.buffer.write(stdout)
        sys.stderr.buffer.write(stderr)
        passed = command_satisfied(check, result.returncode, stdout)
    else:
        with TemporaryDirectory(prefix="cache-", dir=path.parent) as directory:
            sandbox = _assertion_sandbox(
                config, Path.cwd(), Path(directory), Path(config["repo"]), path.parent.parent,
                client_scope="local-assertion",
            )
            passed = _execute_verification(check, sandbox)
    if passed is None:
        print(f"{check.id}: no tests selected")
        return 5
    print(f"{check.id}: {'pass' if passed else 'fail'}")
    return 0 if passed else 1


def main():
    if len(sys.argv) != 4 or sys.argv[1] != "--assert":
        print("only protected workspace assertions are supported", file=sys.stderr)
        return 2
    try:
        return _assertion(Path(sys.argv[2]), int(sys.argv[3]))
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"assertion blocked ({type(exc).__name__})", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
