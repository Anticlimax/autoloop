import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from test_web_api import request, running_server

from autoloop_engine.db import Ledger

CONTRACT = Path(__file__).resolve().parents[1] / "contracts" / "workspace-v1"


@pytest.mark.parametrize("name", [
    "poll-request", "poll-response",
    "handoff-request", "handoff-response",
    "report-request", "report-response",
    "continuation-status-query", "continuation-status-response",
])
def test_contract_examples_match_schema(name):
    schema = json.loads((CONTRACT / f"{name}.schema.json").read_text())
    examples = json.loads((CONTRACT / f"{name}.examples.json").read_text())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
    assert examples
    for example in examples:
        validator.validate(example)
    assert not validator.is_valid({})


def test_workspace_contract_version_endpoint(tmp_path):
    with running_server(Ledger(tmp_path / "ledger.sqlite3")) as port:
        status, body, _ = request(port, "/api/workspace/contract")
    assert status == 200
    assert body == {"version": 1}
