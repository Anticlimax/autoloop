"""Register host-owned workspace contracts without changing task specifications."""

import json
import os

from ..daemon.api import scan_input
from ..daemon.local import wake
from ..db.ledger import _json
from ..live_test.readback import validate_contract
from ..planner.check_commands import validate_rule_runtimes, validate_rules
from ..planner.delivery_contract import PROFILE_NAME, _host_argv, verification_profile
from ..planner.target_availability import validate_target
from .graph import project_tasks, resolve_task
from .workspace_evidence import validate_observations


def register_contracts(ledger, project_id, document):
    if (not isinstance(document, dict) or not document
            or document.keys() - {"workspace_checks", "workspace_release_target", "verification_profiles", "live_tests", "panel_check_rules", "panel_check_runtimes", "panel_routine_checks"}):
        raise ValueError("expected workbench acceptance contracts or an authorized release target")
    with ledger._write() as db:
        project = db.execute("SELECT policy_json FROM projects WHERE id=?", (project_id,)).fetchone()
        if not project:
            raise KeyError(project_id)
        policy = json.loads(project["policy_json"])
        if "workspace_release_target" in document:
            target = document["workspace_release_target"]
            validate_target(target)
            policy["workspace_release_target"] = target
        if "panel_check_rules" in document:
            rules = document["panel_check_rules"]
            validate_rules(rules)
            previous_rules = policy.get("panel_check_rules", {})
            policy["panel_check_rules"] = rules
            if "panel_check_runtimes" in policy:
                policy["panel_check_runtimes"] = {
                    key: version for key, version in policy["panel_check_runtimes"].items()
                    if key in rules and rules[key] == previous_rules.get(key)
                }
        if "panel_check_runtimes" in document:
            runtimes = document["panel_check_runtimes"]
            validate_rule_runtimes(runtimes, policy.get("panel_check_rules", {}))
            policy["panel_check_runtimes"] = runtimes
        if "panel_routine_checks" in document:
            bindings = document["panel_routine_checks"]
            if not isinstance(bindings, list):
                raise ValueError("项目常规检查须绑定已登记的完整命令")
            for binding in bindings:
                if (not isinstance(binding, dict) or binding.keys() != {"argv", "rule"}
                        or not isinstance(binding["rule"], str) or binding["rule"] not in policy.get("panel_check_rules", {})
                        or not _host_argv(binding["argv"]) or not os.path.isabs(binding["argv"][0])):
                    raise ValueError("项目常规检查须绑定已登记的完整命令与规则")
                matches = [c for c in policy.get("panel_checks", []) if c["argv"] == binding["argv"]]
                if not matches:
                    raise ValueError("常规检查不能授予新的宿主命令")
                for check in matches:
                    check["runtime_rule"] = binding["rule"]
        for name, profile in document.get("verification_profiles", {}).items():
            if (not PROFILE_NAME.fullmatch(name) or not isinstance(profile, dict)
                    or profile.get("channel") not in {"browser", "command"}):
                raise ValueError("workspace registration requires a named browser or command profile")
            policy.setdefault("verification_profiles", {})[name] = profile
            if not verification_profile(policy, name):
                raise ValueError("verification profile requires revision, exact scenarios and absolute host probe/command")
        cards = []
        for identifier, spec in document.get("workspace_checks", {}).items():
            task = resolve_task(project_tasks(db, project_id), identifier)
            fields = {"observations", "verification_profile", "manual_checks", "commands", "human_acceptance"}
            if (not isinstance(spec, dict) or type(spec.get("spec_version")) is not int
                    or spec["spec_version"] != task["spec_version"]
                    or not (spec.keys() & fields) or spec.keys() - fields - {"spec_version"}
                    or {"observations", "verification_profile"} <= spec.keys()):
                raise ValueError("contract must match the current card and its exact specification")
            if "observations" in spec:
                validate_observations(spec["observations"])
                if not any(check["method"] == "browser" for check in spec["observations"]):
                    raise ValueError("a browser contract needs a real page observation")
            if "verification_profile" in spec and not verification_profile(policy, spec["verification_profile"]):
                raise ValueError("project has not registered this verification profile")
            manual_ids = {item["id"] for item in json.loads(task["acceptance_criteria_json"])
                          if item["method"] == "manual"}
            bindings = spec.get("manual_checks", {})
            if (not isinstance(bindings, dict) or set(bindings) - manual_ids
                    or not all(_host_argv(argv) for argv in bindings.values())):
                raise ValueError("manual_checks requires exact original manual IDs with absolute commands")
            commands = spec.get("commands", [])
            if not isinstance(commands, list) or not all(_host_argv(argv) for argv in commands):
                raise ValueError("commands must use absolute host executables")
            if "human_acceptance" in spec:
                human = spec["human_acceptance"]
                if (not isinstance(human, dict) or human.keys() != {"criteria", "approver"}
                        or not isinstance(human["approver"], str) or not human["approver"].strip()
                        or not isinstance(human["criteria"], list) or not human["criteria"]
                        or not all(isinstance(item, str) for item in human["criteria"])
                        or len(set(human["criteria"])) != len(human["criteria"])
                        or set(human["criteria"]) - (manual_ids - bindings.keys())):
                    raise ValueError("human_acceptance requires an owner and exact original manual IDs")
            registered = policy.setdefault("workspace_checks", {})
            previous = registered.get(task["id"], {})
            entry = dict(previous) if previous.get("spec_version") == spec["spec_version"] else {}
            if spec.keys() & {"observations", "verification_profile"}:
                entry.pop("observations", None)
                entry.pop("verification_profile", None)
            if commands or bindings:
                entry.pop("automatic", None)
                suite = [*commands, *bindings.values()]
                spec = {**spec, "commands": [list(argv) for argv in dict.fromkeys(
                    tuple(argv) for argv in (*entry.get("commands", []), *suite)
                )], "reuse_pass": True}
            scan_input(spec)
            registered[task["id"]] = {**entry, **spec}
            cards.append(task["id"])
        for identifier, contract in document.get("live_tests", {}).items():
            task = resolve_task(project_tasks(db, project_id), identifier)
            scan_input(contract)
            validate_contract(contract)
            if contract["spec_version"] != task["spec_version"]:
                raise ValueError("真实回执必须对应当前任务版本")
            policy.setdefault("live_tests", {})[task["id"]] = contract
            cards.append(task["id"])
        db.execute("UPDATE projects SET policy_json=? WHERE id=?", (_json(policy), project_id))
    wake(ledger.path.parent)
    return {"project": project_id, "contracts": cards, "target": policy.get("workspace_release_target")}
