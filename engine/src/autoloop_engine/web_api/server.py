"""Loopback-only HTTP entry point for the console and optional frontend build."""

import argparse
import json
import re
from contextlib import closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from subprocess import CalledProcessError
from urllib.parse import parse_qsl, unquote_to_bytes

from ..daemon.api import scan_input
from ..daemon.local import wake
from ..db.ledger import ApprovalDenied, InvalidTransition, Ledger, VersionConflict
from ..planner.spec_compiler import CopilotUnavailable
from ..sandbox.scanner import PlaintextSecretError, SecretScanner
from ..workspace_runs.service import continuation_delivered
from . import workspace_runs
from .activity import CursorExpired
from .backlog import ApprovedPlanSuperseded, create_cards
from .graph import (
    analyze_graph,
    apply_proposal,
    complete_external_wait,
    project_awareness,
    read_board_proposal,
    save_graph,
)
from .intake import (
    IntakeReferenceChanged,
    IntakeRepreviewRequired,
    PanelIntake,
    _project_checks,
)
from .projects import Projects
from .starts import StartUnavailable, agents, control_queue, preflight, request_start
from .steering import LiveRuns
from .t3_usage import T3UsageReader
from .task_copilot import TaskCopilot
from .task_edits import archive_card, refresh_human_brief, update_card
from .viewmodels import ViewModels
from .workspace_evidence import observe

_REQUIRED = {"option_key", "approver_id", "device_id", "idempotency_key"}
_MAX_BODY = 16_384
_WORKSPACE_WRITES = frozenset({"poll", "report", "observe", "check", "handoff"})
_WORKSPACE_ID_HEADER = "X-AutoLoop-Environment-Id"
_WORKSPACE_CONTRACT_VERSION = 1
_BOARD = re.compile(r"/api/projects/([^/]+)/board\Z")
_TASK = re.compile(r"/api/tasks/([^/]+)\Z")
_TASK_BRIEF = re.compile(r"/api/tasks/([\w-]+)/human-brief\Z")
_TASK_EDIT = re.compile(r"/api/tasks/([\w-]+)/update\Z")
_TASK_COPILOT = re.compile(r"/api/tasks/([^/]+)/(notes|ask|propose-edit|apply-proposal)\Z")
_DEBUG = re.compile(r"/api/debug/tasks/([^/]+)\Z")
_DECIDE = re.compile(r"/api/inbox/([^/]+)/decide\Z")
_FILES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".avif": "image/avif",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}
_ERRORS = {
    HTTPStatus.BAD_REQUEST: "请求内容无效，或当前决定不可提交",
    HTTPStatus.NOT_FOUND: "找不到请求的内容",
    HTTPStatus.METHOD_NOT_ALLOWED: "这个地址不支持该操作",
    HTTPStatus.INTERNAL_SERVER_ERROR: "暂时无法读取或保存，请稍后再试",
}


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def decision_payload(data: bytes) -> dict:
    body = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(body, dict) or not _REQUIRED <= body.keys() <= _REQUIRED | {
        "note"
    }:
        raise ValueError("invalid decision fields")
    for field, value in body.items():
        if not isinstance(value, str):
            raise ValueError("invalid decision value")
        if field == "note":
            if len(value) > 2_000 or any(
                not char.isprintable() and char not in "\r\n\t" for char in value
            ):
                raise ValueError("invalid decision note")
        elif not value.isprintable() or len(value) > 256 or value != value.strip():
            raise ValueError("invalid decision identifier")
    if not body["option_key"]:
        raise ValueError("unknown decision option")
    scan_input(body)
    return body


def request_path(target: str) -> str:
    path, _, query = target.partition("?")
    if (
        not path.startswith("/")
        or path.startswith("//")
        or re.search(r"%(?![a-fA-F0-9]{2})", target)
    ):
        raise ValueError("invalid request target")
    path = unquote_to_bytes(path).decode("utf-8")
    query = unquote_to_bytes(query).decode("utf-8")
    if (
        not path.isprintable()
        or "\\" in path
        or "#" in path
        or "?" in path
        or path.startswith("//")
        or any(part in {".", ".."} for part in path.split("/"))
    ):
        raise ValueError("invalid request path")
    scan_input([path, query])
    return path


def activity_parameters(query: str) -> dict:
    pairs = parse_qsl(
        query, keep_blank_values=True, strict_parsing=True, max_num_fields=4
    )
    values = dict(pairs)
    if (
        len(values) != len(pairs)
        or values.keys() - {"project_slug", "before", "after", "limit"}
        or {"before", "after"} <= values.keys()
    ):
        raise ValueError("invalid activity query")
    if "project_slug" in values and not re.fullmatch(
        r"[a-zA-Z0-9_-]{1,100}", values["project_slug"]
    ):
        raise ValueError("invalid activity project")
    limit = values.pop("limit", "25")
    if not re.fullmatch(r"[1-9][0-9]?|100", limit):
        raise ValueError("invalid activity limit")
    return {**values, "limit": int(limit)}


def static_file(root: Path, path: str, *, navigation: bool) -> tuple[Path, str]:
    parts = path.strip("/").split("/") if path != "/" else []
    if any(not part or part.startswith(".") for part in parts):
        raise FileNotFoundError
    relative = Path(*parts) if parts else Path("index.html")
    candidate = (root / relative).resolve()
    if not candidate.is_relative_to(root):
        raise FileNotFoundError
    media = _FILES.get(relative.suffix.lower())
    if media and candidate.is_file() and candidate.suffix.lower() in _FILES:
        return candidate, media
    if (
        candidate.exists()
        and not candidate.is_dir()
        or relative.suffix
        or not navigation
    ):
        raise FileNotFoundError
    index = (root / "index.html").resolve()
    if index.is_relative_to(root) and index.is_file() and index.suffix == ".html":
        return index, _FILES[".html"]
    raise FileNotFoundError


class ConsoleServer(ThreadingHTTPServer):
    def __init__(
        self,
        ledger: Ledger,
        *,
        port: int = 8765,
        approver: str | None = None,
        static_root: Path | None = None,
        workbench_url: str | None = None,
        workbench_environment_id: str | None = None,
        usage_snapshot=None,
        analysis_state: Path | None = None,
    ):
        self.views = ViewModels(ledger, analysis_state=analysis_state)
        self.runner_config = ledger.path.parent / "native-runner.json"
        self.live = LiveRuns(ledger, ledger.path.parent, approver)
        self.intake = PanelIntake(ledger, approver)
        self.projects = Projects(ledger, approver)
        self.copilot = TaskCopilot(self.views, approver, self.runner_config)
        self.approver = approver
        self.workbench_url = workbench_url
        self.workbench_environment_id = workbench_environment_id
        self.usage_snapshot = usage_snapshot
        self.static_root = (
            static_root if static_root is not None else Path.cwd() / "web" / "dist"
        ).resolve()
        super().__init__(("127.0.0.1", port), _ConsoleHandler)


class _ConsoleHandler(BaseHTTPRequestHandler):
    server: ConsoleServer

    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, format, *args):
        # Request URLs and HTTP parser details can contain sensitive input.
        pass

    def _send(self, status, media, data):
        self.send_response_only(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, status, body):
        self._send(
            status, "application/json; charset=utf-8", SecretScanner().json_bytes(body)
        )

    def send_error(self, code, message=None, explain=None):
        if code == HTTPStatus.NOT_IMPLEMENTED:
            code = HTTPStatus.METHOD_NOT_ALLOWED
        self._json(code, {"error": _ERRORS.get(code, _ERRORS[HTTPStatus.BAD_REQUEST])})

    def _body(self, max_bytes: int = _MAX_BODY) -> bytes:
        lengths = self.headers.get_all("Content-Length", [])
        content_types = self.headers.get_all("Content-Type", [])
        if (
            len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,6}", lengths[0])
            or self.headers.get("Transfer-Encoding") is not None
            or len(content_types) != 1
            or self.headers.get_content_type() != "application/json"
        ):
            raise ValueError("invalid decision headers")
        length = int(lengths[0])
        if not 0 < length <= max_bytes:
            raise ValueError("invalid decision size")
        data = self.rfile.read(length)
        if len(data) != length:
            raise ValueError("incomplete decision body")
        return data

    def _read(self, path):
        views = self.server.views
        if match := re.fullmatch(r"/api/projects/([\w-]+)/preflight", path):
            return preflight(views, match[1], self.server.runner_config)
        if path == "/api/agents":
            return {"agents": agents(self.server.runner_config),
                    "workspace_sessions": self.server.runner_config.exists() and
                    json.loads(self.server.runner_config.read_text()).get("workspace_sessions") is True}
        if path == "/api/live-runs":
            return self.server.live.list()
        if path == "/api/overview":
            query = self.path.partition("?")[2]
            cohorts = [value for key, value in parse_qsl(query, keep_blank_values=True)
                       if key == "delivery_cohort"]
            if not cohorts:
                return views.overview()
            if len(cohorts) != 1 or not re.fullmatch(r"0*[1-9][0-9]*", cohorts[0]):
                raise ValueError("invalid delivery cohort")
            return views.overview(delivery_cohort=int(cohorts[0]))
        if path == "/api/inbox":
            return views.inbox()
        if path == "/api/activity":
            return views.activity(**activity_parameters(self.path.partition("?")[2]))
        if path == "/api/workspace/contract":
            return {"version": _WORKSPACE_CONTRACT_VERSION}
        if path == "/api/workspace/continuation-status":
            identifiers = dict(parse_qsl(self.path.partition("?")[2], max_num_fields=2))
            return {
                "delivered": identifiers.keys() == {"thread", "run"}
                and continuation_delivered(views.ledger, **identifiers)
            }
        if match := re.fullmatch(r"/api/projects/([\w-]+)/planning-context", path):
            with closing(views.ledger._connect()) as db:
                db.execute("BEGIN")
                project_id = views._project_row(db, match[1])["id"]
                project = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
                checks = _project_checks(project)
                board = views.board(match[1], db=db, include_analyses=False)
                context = project_awareness(db, project, views.ledger)
            from ..planner.delivery_contract import verification_profile
            profiles = {name: {"scenarios": value["scenarios"], "revision": value["revision"]}
                        for name in json.loads(project["policy_json"]).get("verification_profiles", {})
                        if (value := verification_profile(project["policy_json"], name))}
            board["verification_profiles"] = profiles
            board.pop("analyses", None)
            return {**board, **context, "registered_checks": [
                {"paths": paths, "argv": argv} for paths, argv in checks
            ]}
        if match := re.fullmatch(r"/api/projects/([\w-]+)/graph/proposals/([\w-]{1,100})", path):
            return read_board_proposal(views, match[1], match[2])
        if match := re.fullmatch(r"/api/projects/([\w-]+)/graph", path):
            return views.graph(match[1])
        if match := _BOARD.fullmatch(path):
            return views.board(match[1])
        if (match := _TASK_COPILOT.fullmatch(path)) and match[2] == "notes":
            return self.server.copilot.notes(match[1])
        if match := _TASK.fullmatch(path):
            query = self.path.partition("?")[2]
            integration = [value for key, value in parse_qsl(query, keep_blank_values=True)
                           if key == "integration"] == ["1"]
            return views.task_detail(match[1], integration=integration)
        if match := _DEBUG.fullmatch(path):
            return views.debug_task(match[1])
        raise KeyError(path)

    def _local_origin(self):
        port = self.server.server_port
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        if len(hosts) != 1 or hosts[0] not in (
            f"127.0.0.1:{port}",
            f"localhost:{port}",
        ):
            raise ValueError("invalid local host")
        if origins and origins != [f"http://{hosts[0]}"]:
            raise ValueError("invalid local origin")

    def _workspace_request(self, action):
        if not self.server.approver:
            raise ApprovalDenied("read-only workbench")
        ledger = self.server.views.ledger
        owner = self.server.workbench_environment_id
        supplied = self.headers.get_all(_WORKSPACE_ID_HEADER, [])
        if not owner or supplied != [owner]:
            diagnostic = (
                "workbench_owner_unconfigured" if not owner else
                "workbench_identity_required" if not supplied else
                "workbench_environment_mismatch"
            )
            if action == "poll":
                return {"jobs": [], "diagnostic": diagnostic}
            return {"status": "unavailable", "diagnostic": diagnostic}

        data = json.loads(self._body(262_144 if action == "poll" else _MAX_BODY),
                          object_pairs_hook=_unique_fields)
        if not isinstance(data, dict):
            raise ValueError("expected workspace request object")
        if action == "poll":
            roots = data.get("project_roots")
            if not isinstance(roots, list) or any(
                not isinstance(root, str) or not root.startswith("/") or "\0" in root
                for root in roots
            ):
                raise ValueError("expected workspace project roots")
            return workspace_runs.poll(ledger, project_roots=frozenset(roots),
                                       usage_snapshot=self.server.usage_snapshot)
        if action == "report":
            if not isinstance(data.get("attempt"), str) or not data["attempt"]:
                raise ValueError("expected workspace attempt")
            return workspace_runs.report(ledger, data, analysis_state=self.server.views.analysis_state,
                                         approver=self.server.approver)
        if action == "observe":
            return observe(self.server.views, data)
        if action == "check":
            from .workspace_checks import check_workspace_builder

            return check_workspace_builder(ledger, data)
        return workspace_runs.handoff(ledger, data)

    def _handle(self):
        try:
            self._local_origin()
            path = request_path(self.path)
            if path == "/api" or path.startswith("/api/"):
                intake = self.server.intake
                projects = self.server.projects
                if (self.command == "POST" and path.startswith("/api/workspace/")
                        and (action := path.removeprefix("/api/workspace/")) in _WORKSPACE_WRITES):
                    body = self._workspace_request(action)
                elif route := projects.route(self.command, path):
                    body = projects.handle(
                        route,
                        json.loads(self._body(), object_pairs_hook=_unique_fields)
                        if self.command == "POST"
                        else None,
                    )
                elif route := intake.route(self.command, path):
                    limit = 262_144 if route[0] == "board-proposal" else _MAX_BODY
                    body = intake.handle(
                        route, self._body(limit) if self.command == "POST" else None
                    )
                    if route[0] == "confirm":
                        wake(self.server.live.state)
                elif self.command == "POST" and (archive := re.fullmatch(r"/api/projects/([\w-]+)/tasks/([\w-]+)/archive", path)):
                    payload = json.loads(self._body(), object_pairs_hook=_unique_fields)
                    body = archive_card(self.server.views, archive[1], archive[2], payload, self.server.approver)
                elif self.command == "POST" and (external := re.fullmatch(r"/api/projects/([\w-]+)/tasks/([\w-]+)/complete-external-wait", path)):
                    payload = json.loads(self._body(), object_pairs_hook=_unique_fields)
                    body = complete_external_wait(self.server.views, external[1], external[2], payload, self.server.approver)
                    wake(self.server.live.state)
                elif self.command == "POST" and (retry := re.fullmatch(r"/api/projects/([\w-]+)/tasks/([\w-]+)/recheck", path)):
                    if not self.server.approver:
                        raise ApprovalDenied("read-only workbench")
                    payload = json.loads(self._body(), object_pairs_hook=_unique_fields)
                    if not isinstance(payload, dict) or not isinstance(payload.get("key"), str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", payload["key"]):
                        raise ValueError("expected a stable recheck key")
                    revision = payload.get("verification_revision")
                    if "verification_revision" in payload and (not isinstance(revision, str) or not revision):
                        raise ValueError("expected a registered verification revision")
                    candidate = payload.get("original_candidate")
                    if "original_candidate" in payload and (not isinstance(candidate, str) or
                            not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", candidate)):
                        raise ValueError("expected the original candidate commit")
                    body = workspace_runs.recheck(self.server.views, retry[1], retry[2], payload["key"],
                                                  verification_revision=revision, original_candidate=candidate)
                elif self.command == "POST" and (stop := re.fullmatch(r"/api/projects/([\w-]+)/tasks/([\w-]+)/stop", path)):
                    payload = json.loads(self._body(), object_pairs_hook=_unique_fields)
                    if not isinstance(payload, dict) or set(payload) != {"key"}:
                        raise ValueError("expected stop request key")
                    if not self.server.approver:
                        raise ApprovalDenied("read-only workbench")
                    body = workspace_runs.stop(self.server.views, stop[1], stop[2]) or self.server.live.stop_task(
                        self.server.views, stop[1], stop[2], payload["key"]
                    )
                elif self.command == "POST" and (control := re.fullmatch(r"/api/projects/([\w-]+)/queue", path)):
                    payload = json.loads(self._body(), object_pairs_hook=_unique_fields)
                    body = control_queue(self.server.views, control[1], payload, self.server.approver,
                                         stop_native=self.server.live.stop_task)
                    wake(self.server.live.state)
                elif self.command == "POST" and (start := re.fullmatch(r"/api/projects/([\w-]+)/start", path)):
                    payload = json.loads(self._body(), object_pairs_hook=_unique_fields)
                    body = request_start(self.server.views, start[1], payload,
                                         self.server.approver, self.server.runner_config)
                    wake(self.server.live.state)
                elif self.command == "POST" and (project := re.fullmatch(r"/api/projects/([\w-]+)/backlog", path)):
                    payload = json.loads(self._body(max_bytes=65536), object_pairs_hook=_unique_fields)
                    body = create_cards(self.server.views, project[1], payload, self.server.approver)
                    if body.get("kind") == "recursion_capped":
                        self._json(HTTPStatus.CONFLICT, body)
                        return
                elif self.command == "POST" and (proposal := re.fullmatch(r"/api/projects/([\w-]+)/graph/apply-proposal", path)):
                    payload = json.loads(self._body(max_bytes=262_144), object_pairs_hook=_unique_fields)
                    body = apply_proposal(self.server.views, proposal[1], payload, self.server.approver)
                elif self.command == "POST" and (graph := re.fullmatch(r"/api/projects/([\w-]+)/(graph|graph-analysis)", path)):
                    payload = json.loads(self._body(), object_pairs_hook=_unique_fields)
                    if graph[2] == "graph":
                        body = save_graph(self.server.views, graph[1], payload, self.server.approver)
                        wake(self.server.live.state)
                    else:
                        runtime = self.server.runner_config
                        body = analyze_graph(self.server.views, graph[1], payload, self.server.approver,
                                             json.loads(runtime.read_text()) if runtime.exists() else {})
                elif self.command == "POST" and (brief := _TASK_BRIEF.fullmatch(path)):
                    payload = json.loads(self._body(), object_pairs_hook=_unique_fields)
                    body = refresh_human_brief(self.server.views, brief[1], payload, self.server.approver)
                elif self.command == "POST" and (edit := _TASK_EDIT.fullmatch(path)):
                    payload = json.loads(self._body(max_bytes=65_536), object_pairs_hook=_unique_fields)
                    body = update_card(self.server.views.ledger, edit[1], payload, self.server.approver)
                    if "manual_closeout" in payload["changes"]:
                        wake(self.server.live.state)
                elif self.command == "POST" and (copilot := _TASK_COPILOT.fullmatch(path)):
                    payload = json.loads(self._body(), object_pairs_hook=_unique_fields)
                    body = self.server.copilot.post(copilot[2], copilot[1], payload)
                elif self.command == "POST" and path.startswith("/api/live-runs/"):
                    body = self.server.live.control(path.removeprefix("/api/live-runs/"), self._body())
                elif self.command == "POST":
                    match = _DECIDE.fullmatch(path)
                    if not match:
                        raise KeyError(path)
                    body = self.server.views.decide(
                        match[1], self.server.approver, decision_payload(self._body())
                    )
                    wake(self.server.live.state)
                else:
                    body = self._read(path)
                self._json(HTTPStatus.OK, body)
            elif self.command in ("GET", "HEAD"):
                if self.server.workbench_url:
                    if path != "/":
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    self.send_response_only(HTTPStatus.TEMPORARY_REDIRECT)
                    self.send_header("Location", self.server.workbench_url)
                    self.send_header("Content-Length", "0")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                accept = self.headers.get("Accept", "")
                asset, media = static_file(
                    self.server.static_root,
                    path,
                    navigation=not accept or "text/html" in accept or "*/*" in accept,
                )
                data = asset.read_bytes()
                if media.startswith("text/") or media in (
                    "application/json",
                    "application/manifest+json",
                    "image/svg+xml",
                ):
                    SecretScanner().check(data)
                self._send(HTTPStatus.OK, media, data)
            else:
                self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)
        except (KeyError, FileNotFoundError):
            self.send_error(HTTPStatus.NOT_FOUND)
        except (ApprovedPlanSuperseded, StartUnavailable) as exc:
            self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except (IntakeRepreviewRequired, IntakeReferenceChanged) as exc:
            status = HTTPStatus.CONFLICT if isinstance(exc, IntakeReferenceChanged) else HTTPStatus.BAD_REQUEST
            self._json(status, {"error": str(exc), "code": "repreview_required"})
        except VersionConflict:
            self._json(HTTPStatus.CONFLICT, {"error": "任务已更新，请重新载入后编辑"})
        except CopilotUnavailable:
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "任务 AI 暂时不可用，请稍后再试"})
        except CursorExpired:
            self._json(HTTPStatus.GONE, {"error": "cursor_expired"})
        except (
            ApprovalDenied,
            InvalidTransition,
            ValueError,
            TimeoutError,
            RecursionError,
            PermissionError,
            CalledProcessError,
        ):
            self.send_error(HTTPStatus.BAD_REQUEST)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR)

    do_GET = do_HEAD = do_POST = _handle


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="启动本机 AutoLoop 控制台")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--approver", help="本机宿主已绑定的审批人；留空则只读")
    parser.add_argument("--static-root", type=Path)
    parser.add_argument("--workbench-url", help="将旧的控制台入口转到 T3 工作台")
    parser.add_argument("--workbench-environment-id-file", type=Path,
                        help="此 Engine 唯一绑定的 T3 userdata/environment-id 文件")
    args = parser.parse_args(argv)
    if not args.db.is_file():
        parser.error("请选择已有的本机账本")
    if not 0 <= args.port <= 65535:
        parser.error("端口需在 0–65535 范围内")
    if args.workbench_url and not re.fullmatch(
        r"http://(?:127[.]0[.]0[.]1|localhost):[0-9]{1,5}/autoloop", args.workbench_url
    ):
        parser.error("工作台地址须指向本机 T3 的 /autoloop")
    if args.approver is not None:
        try:
            scan_input(args.approver)
        except PlaintextSecretError:
            parser.error("审批人标识不能包含凭据")
    workbench_environment_id = None
    if args.workbench_environment_id_file is not None:
        try:
            workbench_environment_id = args.workbench_environment_id_file.read_text().strip()
        except (OSError, UnicodeError):
            parser.error("无法读取 T3 环境身份文件")
        if not re.fullmatch(r"[!-~]{1,256}", workbench_environment_id):
            parser.error("T3 环境身份无效")
    usage_reader = None
    if args.approver and args.workbench_url and workbench_environment_id:
        usage_reader = T3UsageReader(
            args.workbench_url, args.workbench_environment_id_file, workbench_environment_id
        )
    with ConsoleServer(
        Ledger(args.db),
        port=args.port,
        approver=args.approver,
        static_root=args.static_root,
        workbench_url=args.workbench_url,
        workbench_environment_id=workbench_environment_id,
        usage_snapshot=usage_reader.current if usage_reader else None,
        analysis_state=(args.workbench_environment_id_file.with_name("statev2.sqlite")
                        if args.workbench_environment_id_file else None),
    ) as server:
        print(f"http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
