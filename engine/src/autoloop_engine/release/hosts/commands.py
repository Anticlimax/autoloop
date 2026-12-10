"""Release host driven by registered commands with JSON inputs and results."""

import json
import subprocess
from pathlib import Path

from ...db.ledger import _json

_PHASES = {"health", "prepare", "quiescent", "activate", "rollback", "readback"}


def validate_commands(plan, phases):
    if plan["commands"].keys() != phases or not all(
        isinstance(argv, list) and argv and isinstance(argv[0], str) and Path(argv[0]).is_absolute()
        and all(isinstance(arg, str) for arg in argv) for argv in plan["commands"].values()
    ):
        raise ValueError("release plan requires absolute host commands for all phases")


class CommandReleaseHost:
    def validate(self, plan):
        validate_commands(plan, _PHASES)
        if "default_assertions" in plan:
            raise ValueError("default release readback requires host health on the exact target entrypoint")

    def call(self, plan, phase, context, directory, *, timeout):
        result = subprocess.run(
            plan["commands"][phase], input=_json(context), cwd=directory,
            capture_output=True, text=True, timeout=timeout, check=True,
        )
        body = json.loads(result.stdout)
        if not isinstance(body, dict):
            raise ValueError(f"invalid {phase} response")
        return body

    def compatibility(self, ledger, plan, plans, context, directory, live_version):
        return {}

    def default_health_evidence(self, version):
        raise ValueError("host does not provide default health evidence")
