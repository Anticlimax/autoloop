import pytest

from autoloop_engine.web_api.workspace_evidence import (
    validate_observations,
    verify_workspace_evidence,
)


@pytest.mark.parametrize(
    "method,target,field,expected",
    [
        ("browser", "http://127.0.0.1:8770/autoloop", "visibleText", "LOGISTICS-014"),
        ("computer", "T3 Code", "application", "T3 Code"),
        ("readback", "LOGISTICS-021", "state", "Blocked"),
    ],
)
def test_observations_bind_run_target_and_original_assertion(
    method, target, field, expected
):
    criterion = dict(
        id="one",
        method=method,
        target=target,
        field=field,
        operator="equals",
        expected=expected,
    )
    validate_observations([criterion])
    receipt = dict(
        id="one",
        item="observed",
        thread="th",
        run="r",
        method=method,
        target=target,
        field=field,
        value=expected,
    )

    def verify(observed):
        return verify_workspace_evidence([criterion], observed, thread="th", run="r")[
            "passed"
        ]

    assert verify([receipt])
    assert not verify([dict(receipt, id="other")])
    assert not verify([])
    assert not verify([dict(receipt, run="old")])
    assert not verify([dict(receipt, target="another")])
    assert not verify([dict(receipt, value="mismatch")])
    assert not verify([dict(receipt, issue="observation unavailable")])
