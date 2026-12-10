"""Select and validate native release operations for the local workbench."""

import ast
import json
import re
import sqlite3
import subprocess
from contextlib import closing
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urljoin
from urllib.request import ProxyHandler, build_opener

from ....merge.worktree import _git
from ...contracts import DEFAULT_HEALTH, FULL_OID
from ..commands import CommandReleaseHost, validate_commands
from . import launchd

_CONTRACT_ENDPOINT = "/api/workspace/contract"
_ENGINE_VERSION_SOURCE = "src/autoloop_engine/web_api/server.py"
_T3_VERSION_SOURCE = "apps/server/src/autoloop/taskSessions.ts"
# W2 can share its handshake constant with the host through this declaration.
_T3_VERSION_DECLARATION = re.compile(
    r"^(?:export )?const WORKSPACE_CONTRACT_VERSION[ \t]*=[ \t]*([1-9][0-9]{0,8})(?: as const)?;?[ \t]*$",
    re.MULTILINE,
)


def _protocol_major(value):
    return value if type(value) is int and value > 0 else None


def _committed_protocol_major(component, repo, commit):
    """Read the exact release's version declaration without running its code."""
    source = _ENGINE_VERSION_SOURCE if component == "engine" else _T3_VERSION_SOURCE
    try:
        result = _git(Path(repo), "show", f"{commit}:{source}", check=False, timeout=2)
        if result.returncode:
            return None
        if component == "engine":
            declarations = [
                node.value for node in ast.parse(result.stdout).body
                if isinstance(node, ast.Assign)
                and any(isinstance(name, ast.Name) and name.id == "_WORKSPACE_CONTRACT_VERSION"
                        for name in node.targets)
            ]
            if len(declarations) == 1 and isinstance(declarations[0], ast.Constant):
                return _protocol_major(declarations[0].value)
        else:
            declarations = _T3_VERSION_DECLARATION.findall(result.stdout)
            if len(declarations) == 1:
                return int(declarations[0])
    except (OSError, SyntaxError, subprocess.SubprocessError):
        pass
    return None


def _live_protocol_major(ledger, peer, directory, live_version):
    if peer is None:
        return None
    try:
        if peer["launchd"]["component"] == "engine":
            url = urljoin(peer["launchd"]["health_url"], _CONTRACT_ENDPOINT)
            with build_opener(ProxyHandler({})).open(url, timeout=2) as response:
                if response.status != 200 or response.geturl() != url:
                    return None
                raw = response.read(1025)
                if len(raw) > 1024:
                    return None
                body = json.loads(raw)
                return _protocol_major(body.get("version")) if isinstance(body, dict) else None

        with closing(ledger._connect()) as db:
            project = db.execute("SELECT repo_path FROM projects WHERE id=?", (peer["project"],)).fetchone()
        if project:
            live = live_version(peer, {"target": peer["target"]}, directory)
            return _committed_protocol_major("t3", project["repo_path"], live)
    except (OSError, ValueError, HTTPException, KeyError, sqlite3.OperationalError, subprocess.SubprocessError):
        pass
    return None


def _protocol_compatibility(ledger, plan, peer, ctx, directory, live_version):
    component = plan["launchd"]["component"]
    candidate = _committed_protocol_major(component, ctx["repo"], ctx["commit"])
    peer_major = _live_protocol_major(ledger, peer, directory, live_version)
    engine, t3 = (candidate, peer_major) if component == "engine" else (peer_major, candidate)
    versions = {"engine_major": engine, "t3_major": t3}
    if engine is None or t3 is None:
        return {**versions, "status": "unknown", "warning": (
            f"Workspace protocol compatibility unknown (Engine={engine or 'unknown'}, T3={t3 or 'unknown'})"
        )}
    if engine != t3:
        return {**versions, "status": "incompatible", "error": (
            f"Workspace protocol major mismatch: Engine v{engine}, T3 v{t3}; release blocked before activation"
        )}
    return {**versions, "status": "compatible"}


class NativeReleaseHost(CommandReleaseHost):
    def validate(self, plan):
        validate_commands(plan, {"readback"})
        settings = plan["launchd"]
        component = settings["component"]
        if component not in {"engine", "t3"} or len(settings["agents"]) != (2 if component == "engine" else 1):
            raise ValueError("launchd plan requires the registered component services")
        paths = [*settings["agents"], *(settings[k] for k in ("releases_dir", "staging_dir", "sessions_db"))]
        if not all(Path(path).is_absolute() for path in paths):
            raise ValueError("launchd plan requires absolute local paths")
        packages = settings.get("prepared_packages", {})
        if not isinstance(packages, dict) or not all(
            FULL_OID.fullmatch(tree) and isinstance(path, str) and Path(path).is_absolute()
            for tree, path in packages.items()
        ):
            raise ValueError("prepared packages require exact Git trees and absolute paths")
        if settings.get("full_build") and not Path(settings["full_build"][0]).is_absolute():
            raise ValueError("full build must be a registered absolute host command")
        if "default_assertions" in plan and (
            plan["default_assertions"] != [DEFAULT_HEALTH]
            or settings.get("health_url") != plan["target"]["entrypoint"]
        ):
            raise ValueError("default release readback requires launchd health on the exact target entrypoint")

    def call(self, plan, phase, context, directory, *, timeout):
        if phase == "prepare":
            return launchd.prepare_bounded(plan, context, directory, timeout)
        if phase in launchd.PHASES:
            return launchd.PHASES[phase](plan, context, directory)
        return super().call(plan, phase, context, directory, timeout=timeout)

    def compatibility(self, ledger, plan, plans, context, directory, live_version):
        opposite = {"engine": "t3", "t3": "engine"}[plan["launchd"]["component"]]
        peers = [value for value in plans if value.get("launchd", {}).get("component") == opposite
                 and value["target"]["environment"] == plan["target"]["environment"]]
        peer = peers[0] if len(peers) == 1 else None
        return _protocol_compatibility(ledger, plan, peer, context, directory, live_version)

    def default_health_evidence(self, version):
        return (f"launchd verified listener and release {version['commit']}; "
                f"HTTP 200 at {version['target']['entrypoint']}")


NATIVE_HOST = NativeReleaseHost()
