import pytest

from autoloop_engine.daemon.worker import (
    BuilderNeedsInput,
    WorkerReplyInvalid,
    _builder_files,
    _reply,
)


def test_native_builder_uses_exact_references_and_preserves_commit_scope_contract():
    original = "first\r\nsecond\r\n"
    reply = {
        "files": [{"path": "changed.txt", "contents": "new\n"}],
        "source_paths": ["reference.txt"],
    }
    assert _builder_files(reply, {"reference.txt": original}) == {
        "files": {"changed.txt": "new\n", "reference.txt": original}
    }
    with pytest.raises(WorkerReplyInvalid):
        _builder_files(reply, {})
    with pytest.raises(WorkerReplyInvalid):
        _builder_files(
            {**reply, "source_paths": ["changed.txt"]}, {"changed.txt": original}
        )
    with pytest.raises(BuilderNeedsInput):
        _builder_files({"files": [], "source_paths": []}, {})


def test_unstructured_agent_final_reply_has_a_distinct_failure():
    with pytest.raises(WorkerReplyInvalid):
        _reply(({"type": "result", "result": "I need a reference file."},))
