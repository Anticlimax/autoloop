"""Run a project's registered scenarios with proof of the intended environment."""

import os
import subprocess
from pathlib import Path
from xml.etree import ElementTree

from ..merge.refinery import suite_identity
from .host_check_process import run as run_host_check


def profile_key(name, profile):
    return suite_identity(name, [profile["revision"], profile["probe"], profile["command"], profile["scenarios"]])


def retained_business_report(ledger, job, scenarios):
    outcome = job.get("outcome") or {}
    previous = {case["id"]: case["status"] for case in outcome.get("scenarios", [])}
    if outcome.get("status") != "failed" or "failed" not in previous.values() or previous.keys() != set(scenarios):
        return False
    if not job.get("evidence"):
        return False
    try:
        log = Path(job["evidence"]).resolve(strict=True)
        root = (ledger.path.parent / "workspace-reviews").resolve()
        if not log.is_file() or log.name != "checks.log" or not log.is_relative_to(root):
            return False
        cases = _read_report(log.with_name("scenarios.xml"), set(scenarios))
    except (OSError, ValueError, ElementTree.ParseError):
        return False
    return previous == {name: case["status"] for name, case in cases.items()}


def _run_profile_stage(argv, checkout, log, stage, timeout, **kwargs):
    def record(message):
        if log != subprocess.DEVNULL:
            log.write((message + "\n").encode("utf-8", errors="backslashreplace"))
            log.flush()

    record(f"{stage}开始（上限 {timeout} 秒）")
    try:
        result = run_host_check(argv, cwd=checkout, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        reason = f"{stage}超时（{timeout} 秒）"
    except InterruptedError:
        reason = f"{stage}已中断"
    except OSError as exc:
        reason = f"{stage}未启动（{exc.strerror or type(exc).__name__}）"
    else:
        reason = (f"{stage}被信号 {-result.returncode} 终止" if result.returncode < 0
                  else f"{stage}退出码 {result.returncode}")
        record(reason)
        return result.returncode, reason
    record(reason)
    return None, reason


def probe_profile(profile, checkout, log):
    code, reason = _run_profile_stage(profile["probe"], checkout, log, "环境探针", 15)
    return reason if code != 0 else None


def verify_profile(name, profile, checkout, log_file, *, cached=None):
    report = log_file.with_name("scenarios.xml")
    env = {**os.environ, "AUTOLOOP_JUNIT": str(report)}
    result = {"status": "failed", "failure_kind": "environment", "evidence": str(log_file),
              "profile_key": profile_key(name, profile)}
    with log_file.open("ab") as log:
        if failure := probe_profile(profile, checkout, log):
            return {**result, "reason": f"未进入要求的验收环境（{name}）：{failure}，业务场景未执行"}
        if cached and cached.evidence_path and Path(cached.evidence_path).is_file():
            cached_report = Path(cached.evidence_path).with_name("scenarios.xml")
            try:
                prior = _read_report(cached_report, set(profile["scenarios"]))
            except (ValueError, OSError, ElementTree.ParseError):
                prior = {}
            if len(prior) == len(profile["scenarios"]) and all(case["status"] == "passed" for case in prior.values()):
                return {**result, "status": "done", "failure_kind": None,
                        "reason": "沿用同一代码、验收配置和场景的通过回执",
                        "receipt": cached.id, "evidence": cached.evidence_path,
                        "outcome": {"profile": name, "revision": profile["revision"], "status": "passed",
                                    "scenarios": [{"id": case, **prior[case]} for case in profile["scenarios"]]}}
        code, reason = _run_profile_stage(profile["command"], checkout, log, "业务场景命令", 300, env=env)
        if code is None:
            return {**result, "reason": f"验收环境执行中断（{name}）：{reason}，查看原始日志"}
    checks = {}
    if report.is_file():
        try:
            checks = _read_report(report, set(profile["scenarios"]))
        except (ValueError, OSError, ElementTree.ParseError):
            pass
    ordered = [{"id": case, **checks.get(case, {"status": "unverified", "actual": ""})}
               for case in profile["scenarios"]]
    outcome = {"profile": name, "revision": profile["revision"], "scenarios": ordered}
    incomplete = any(item["status"] not in ("passed", "failed") for item in ordered)
    if code not in (0, 1) or incomplete or (code == 1 and
            all(item["status"] == "passed" for item in ordered)):
        return {**result, "failure_kind": "evidence", "outcome": {**outcome, "status": "unverified"},
                "reason": f"验收未取得完整通过或失败结果（{name}）：{reason}，查看原始日志"}
    failed = [item["id"] for item in ordered if item["status"] == "failed"]
    return {**result, "status": "failed" if failed else "done",
            "failure_kind": "business" if failed else None,
            "reason": "业务场景未达标：" + "、".join(failed) if failed else "指定业务场景均已通过",
            "outcome": {**outcome, "status": "failed" if failed else "passed"}}


def _read_report(path: Path, cases):
    if path.stat().st_size > 8_000_000:
        raise ValueError("scenario report too large")
    result = {}
    for case in ElementTree.parse(path).iter("testcase"):
        name = case.get("name", "")
        # pytest emits either test_d01 or test_spoken_order[D01].
        identifier = name.rpartition("[")[2].removesuffix("]") if "[" in name else name.removeprefix("test_")
        identifier = next((key for key in cases if key.casefold() == identifier.casefold()), None)
        if identifier is None:
            continue
        if identifier in result:
            raise ValueError("duplicate scenario")
        failure = case.find("failure")
        invalid = case.find("error") is not None or case.find("skipped") is not None
        result[identifier] = {
            "status": "unverified" if invalid else "failed" if failure is not None else "passed",
            "actual": (failure.get("message", "")[:300] if failure is not None else ""),
        }
    return result
