import json
import os
import shutil
import sys
import time
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import Mock

import pytest
from test_daemon_mcp import ASSERT, PROJECT, cli, direct_plan
from test_daemon_mcp import isolated as isolated
from test_daemon_mcp import offline_runner as offline_runner

from autoloop_engine.daemon.entry import run_daemon
from autoloop_engine.daemon.local import config
from autoloop_engine.daemon.worker import _assertion_sandbox
from autoloop_engine.db.ledger import Ledger
from autoloop_engine.models import TaskState
from autoloop_engine.sandbox import srt
from autoloop_engine.sandbox.macos import LoopbackGateway, MacSandbox, SandboxError
from autoloop_engine.sandbox.srt import (
    SRT_VERSION,
    SandboxUnavailable,
    SrtSandboxBackend,
    select_sandbox,
)


@pytest.fixture
def scoped_paths(tmp_path):
    project = tmp_path / "project-a"
    other_project = tmp_path / "project-b"
    cache = tmp_path / "cache"
    for path in (project, other_project, cache):
        path.mkdir(mode=0o700)
    return project, other_project, cache


def test_deterministic_policy_limits_reads_writes_and_network(scoped_paths):
    project, other_project, cache = scoped_paths
    backend = SrtSandboxBackend(
        project,
        cache,
        executable=Path(sys.executable),
        client_scope="tenant-a",
        allowed_domains=("Z.example.", "a.example", "z.example"),
        gateway=LoopbackGateway("codex", "test", 8012),
    )
    policy = backend.settings()
    fs = policy["filesystem"]
    assert fs["denyRead"] == ["/"]
    visible = {Path(entry["path"]) for entry in fs["allowRead"]}
    assert {project, cache} <= visible
    assert not any(other_project.is_relative_to(path) for path in visible)
    assert fs["allowWrite"] == [{"path": str(cache), "literal": True}]
    assert {"path": str(project / ".git"), "literal": True} in fs["denyWrite"]
    assert {
        entry["path"]
        for entry in backend.settings(worktree_write=True)["filesystem"]["allowWrite"]
    } == {str(project), str(cache)}
    assert policy["network"]["allowedDomains"] == [
        "a.example:443",
        "z.example:443",
    ]
    assert policy["network"]["socksProxyPort"] == 8012
    assert policy["network"]["strictAllowlist"] is True
    assert policy["network"]["allowLocalBinding"] is False
    with pytest.raises(SandboxError, match="no network"):
        backend.settings(private_input=True)
    offline = replace(backend, gateway=None, allowed_domains=()).settings(
        private_input=True
    )
    assert offline["network"]["allowedDomains"] == []
    assert offline["network"]["deniedDomains"] == ["*"]
    assert offline["filesystem"]["allowWrite"] == []


@pytest.mark.parametrize(
    "name",
    [
        "*",
        "*.example.org",
        "https://example.org",
        "127.0.0.1",
        "gateway.localhost",
        "user@example.org",
        "example.org:444",
    ],
)
def test_rejects_ambiguous_or_overbroad_domains(name):
    with pytest.raises(ValueError, match="exact DNS names"):
        srt._domains([name])


def test_selection_default_observable_fallback_and_strict_block(
    monkeypatch, scoped_paths
):
    project, _, cache = scoped_paths
    seatbelt = MacSandbox(project, cache)
    find = Mock(return_value=None)
    monkeypatch.setattr(srt, "_find_srt", find)
    monkeypatch.setattr(srt.sys, "platform", "darwin")
    default = select_sandbox(seatbelt, client_scope="tenant-a", settings={})
    assert default.backend is seatbelt and default.level == "macos-seatbelt"
    assert default.fallback_reason is None
    find.assert_not_called()
    fallback = select_sandbox(
        seatbelt, client_scope="tenant-a", settings={"backend": "srt"}
    )
    assert fallback.backend is seatbelt and fallback.level == "macos-seatbelt"
    assert fallback.fallback_reason == "srt_missing"
    with pytest.raises(SandboxUnavailable, match="srt_required_but_missing"):
        select_sandbox(
            seatbelt, client_scope="tenant-a", settings={"strict_network": True}
        )


def test_selector_requires_reviewed_srt_version(monkeypatch, scoped_paths):
    project, _, cache = scoped_paths
    seatbelt = MacSandbox(project, cache)
    monkeypatch.setattr(srt, "_find_srt", lambda _: Path(sys.executable))
    probe = Mock()
    monkeypatch.setattr(srt.subprocess, "run", probe)
    probe.return_value.stdout = b"0.0.1\n"
    with pytest.raises(SandboxUnavailable, match="srt_unsupported_version"):
        select_sandbox(seatbelt, client_scope="tenant-a", settings={"backend": "srt"})
    probe.return_value.stdout = SRT_VERSION.encode()
    selected = select_sandbox(
        seatbelt, client_scope="tenant-a", settings={"strict_network": True}
    )
    assert selected.level == "srt" and selected.fallback_reason is None
    assert isinstance(selected.backend, SrtSandboxBackend)
    assert selected.backend.client_scope == "tenant-a"


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_command_passes_anonymous_policy_without_ambient_credentials(
    monkeypatch, scoped_paths, platform
):
    monkeypatch.setattr(srt.sys, "platform", platform)
    lookup = Mock(return_value=[(None, None, None, "", ("127.0.0.1", 8012))])
    monkeypatch.setattr(srt.socket, "getaddrinfo", lookup)
    project, _, cache = scoped_paths
    backend = SrtSandboxBackend(
        project,
        cache,
        executable=Path(sys.executable),
        client_scope="tenant-a",
        gateway=LoopbackGateway("codex", "fixture", 8012),
    )
    process = object()
    seen = []
    scratch = []
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-fixture")
    monkeypatch.setenv("HTTP_PROXY", "http://untrusted.invalid:9000")

    @contextmanager
    def opened(self, argv, env, *, pass_fds, cleanup_grace):
        (fd,) = pass_fds
        seen.append(fd)
        metadata = os.fstat(fd)
        assert metadata.st_nlink == 0 and not metadata.st_mode & 0o077
        assert argv[:7] == (
            str(backend.executable),
            "--settings",
            f"{'/dev/fd' if sys.platform == 'darwin' else '/proc/self/fd'}/{fd}",
            "--control-fd",
            str(fd),
            "--",
            "/usr/bin/env",
        )
        assert argv[7:] == (
            "-u",
            "FTP_PROXY",
            "-u",
            "ftp_proxy",
            "-u",
            "RSYNC_PROXY",
            "-u",
            "GIT_SSH_COMMAND",
            "-u",
            "SRT_SSH_PROXY_COMMAND",
            "/bin/echo",
            "literal arg",
        )
        assert env["OPENAI_BASE_URL"] == f"http://127.0.0.1:{backend.gateway.port}"
        assert env.get("SOCAT_PREFERRED_RESOLVE_IP") == (
            "4" if platform == "linux" else None
        )
        assert env["OPENAI_API_KEY"] == "autoloop-local-gateway"
        assert "HTTP_PROXY" not in env
        scratch.append(Path(env["TMPDIR"]))
        assert scratch[0].is_dir() and not scratch[0].stat().st_mode & 0o077
        assert cleanup_grace > 0
        yield process

    monkeypatch.setattr(MacSandbox, "_open_process", opened)
    with pytest.raises(RuntimeError, match="fixture interrupted"):
        with backend.open(
            ("/bin/echo", "literal arg"), provider_endpoint_var="OPENAI_BASE_URL"
        ) as running:
            assert running is process
            with pytest.raises(OSError):
                os.fstat(seen[0])
            raise RuntimeError("fixture interrupted")
    assert sorted(p.name for p in cache.parent.iterdir()) == [
        "cache",
        "project-a",
        "project-b",
    ]
    assert not scratch[0].exists()
    assert backend.settings()["network"]["socksProxyPort"] == 8012
    assert backend.gateway.port == (1080 if platform == "linux" else 8012)
    if platform == "linux":
        lookup.assert_called_once_with(
            "localhost", 8012, family=srt.socket.AF_INET, type=srt.socket.SOCK_STREAM
        )
        lookup.return_value[0] = (None, None, None, "", ("192.0.2.1", 8012))
        with pytest.raises(
            SandboxUnavailable, match="srt_gateway_loopback_unavailable"
        ):
            with backend.open(("/bin/echo",), provider_endpoint_var="OPENAI_BASE_URL"):
                pytest.fail("unexpected launch")
    else:
        lookup.assert_not_called()


def test_linux_assertions_require_an_offline_backend(monkeypatch, scoped_paths):
    project, repo, cache = scoped_paths
    monkeypatch.setattr(srt.sys, "platform", "linux")
    monkeypatch.setattr(srt, "_find_srt", lambda _: Path(sys.executable))
    probe = Mock()
    monkeypatch.setattr(srt.subprocess, "run", probe)
    probe.return_value.stdout = SRT_VERSION.encode()
    from autoloop_engine.daemon import local

    monkeypatch.setattr(local, "_git", Mock(return_value=Mock(stdout=f"{repo}\n")))
    backend = _assertion_sandbox(
        {}, project, cache, repo, cache.parent, client_scope="tenant-a"
    )
    assert isinstance(backend, SrtSandboxBackend)
    assert backend.client_scope == "tenant-a"
    assert backend.gateway is None
    policy = backend.settings()
    assert policy["network"]["deniedDomains"] == ["*"]
    assert policy["filesystem"]["allowWrite"] == [{"path": str(cache), "literal": True}]
    with pytest.raises(PermissionError, match="overlaps protected project"):
        _assertion_sandbox(
            {"runtime_read": [str(repo)]},
            project,
            cache,
            repo,
            cache.parent,
            client_scope="tenant-a",
        )
    monkeypatch.setattr(srt, "_find_srt", lambda _: None)
    with pytest.raises(SandboxUnavailable, match="srt_required_but_missing"):
        _assertion_sandbox(
            {}, project, cache, repo, cache.parent, client_scope="tenant-a"
        )


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"authorized fixture")

    def log_message(self, *args):
        pass


@contextmanager
def _listener():
    with HTTPServer(("127.0.0.1", 0), _Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def srt_tools():
    if sys.platform not in {"darwin", "linux"}:
        pytest.skip("real srt test requires Seatbelt or bubblewrap")
    launcher, node = (shutil.which(tool) for tool in ("srt", "node"))
    if not launcher or not node:
        pytest.skip("real srt test requires srt and Node.js on PATH")
    if sys.platform == "linux" and any(
        shutil.which(tool) is None for tool in ("bwrap", "socat", "rg")
    ):
        pytest.skip("real srt test requires bubblewrap, socat and ripgrep on Linux")
    return tuple(dict.fromkeys(Path(path).parent for path in (launcher, node)))


@pytest.mark.slow
def test_real_srt_project_and_egress_boundary(scoped_paths, srt_tools):
    curl = shutil.which("curl")
    if not curl:
        pytest.skip("real srt network test requires curl")
    project, other, cache = scoped_paths
    (project / "input").write_text("local fixture")
    (other / "input").write_text("other fixture")
    (project / "other-link").symlink_to(other / "input")
    curl = Path(curl).resolve()
    with _listener() as allowed, _listener() as blocked:
        seatbelt = MacSandbox(
            project,
            cache,
            runtime_read=(curl,),
            executable_dirs=srt_tools,
            gateway=LoopbackGateway("codex", "fixture", allowed),
        )
        backend = select_sandbox(
            seatbelt, settings={"strict_network": True}, client_scope="tenant-a"
        ).backend
        result = backend.run(
            (
                "/bin/sh",
                "-ec",
                'test "$(cat input)" = "local fixture" && '
                '! cat "$1" && ! cat other-link && ! touch unexpected && touch "$2" && '
                '"$3" -fsS --max-time 3 "$OPENAI_BASE_URL/" && '
                '! "$3" -fsS --max-time 3 "$4"',
                "fixture",
                str(other / "input"),
                str(cache / "ok"),
                str(curl),
                f"http://127.0.0.1:{blocked}/",
            ),
            provider_endpoint_var="OPENAI_BASE_URL",
        )
        assert result.returncode == 0, result.stderr.decode()
        assert result.stdout == b"authorized fixture"
        assert (cache / "ok").is_file() and not (project / "unexpected").exists()
        assert not (other / "output").exists()

        offline = replace(backend, gateway=None)
        result = offline.run(
            (
                "/bin/sh",
                "-ec",
                'touch own-output && ! touch "$1" && ! "$2" -fsS --max-time 3 "$3"',
                "fixture",
                str(other / "output"),
                str(curl),
                f"http://127.0.0.1:{allowed}/",
            ),
            worktree_write=True,
        )
        assert result.returncode == 0 and not result.stdout, result.stderr.decode()
        assert (project / "own-output").is_file() and not (other / "output").exists()
    private_read = offline.run(
        ("/bin/sh", "-ec", '! touch "$1" && wc -c', "fixture", str(cache / "no")),
        stdin=b"fixture-only",
        private_input=True,
    )
    assert private_read.returncode == 0, private_read.stderr.decode()
    assert private_read.stdout.strip() == b"12"
    assert not (cache / "no").exists()


@pytest.mark.slow
def test_local_worker_records_real_srt_startup(
    srt_tools, isolated, offline_runner, monkeypatch
):
    state, _ = isolated
    binaries, settings = offline_runner
    monkeypatch.setenv("PATH", f"{binaries}:{os.environ['PATH']}")
    settings["assertions"] = [ASSERT]
    settings["assertion_executable_dirs"] = list(map(str, srt_tools))
    for role in ("builder", "verifier"):
        route = settings[role]
        route["sandbox"] = {"strict_network": True}
        route["executable_dirs"].extend(map(str, srt_tools))
    settings_path = state / "srt-runner.json"
    settings_path.write_text(json.dumps(settings))
    settings_path.chmod(0o600)
    settings = config(settings_path)
    task = cli(state, "task", "add", "SRT local Worker fixture")["id"]
    plan = state / "srt-plan.json"
    plan.write_text(json.dumps(direct_plan("source.txt", "SRT fixture")))
    cli(state, "task", "plan", task, str(plan), "--expected-version", "1")
    ledger = Ledger(state / "ledger.sqlite3")
    deadline = time.monotonic() + 20
    while True:
        run_daemon(ledger, PROJECT, settings, state, once=True)
        actual = ledger.get_task(task).state
        if (
            actual in (TaskState.DONE, TaskState.BLOCKED)
            or time.monotonic() >= deadline
        ):
            break
        time.sleep(0.05)
    receipts = [
        json.loads(path.read_text()) for path in (state / "runs").glob("*/receipt.json")
    ]
    assert actual == TaskState.DONE, receipts
    assert len(receipts) == 2
    for receipt in receipts:
        summary = receipt["summary"]
        assert receipt["succeeded"]
        assert summary["sandbox"] == {"selected": "srt", "level": "srt"}
        assert summary["startup"]["session_id"].startswith("offline-")
