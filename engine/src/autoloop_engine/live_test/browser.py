"""Host-owned Chromium checks with a private profile and a bounded CDP session."""

import base64
import json
import os
import shutil
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

VIEWPORTS = {"desktop": (1280, 800), "mobile": (390, 844)}


CONSOLE_ERROR = "Chromium 页面控制台报告错误，详见双端验收记录"


class BrowserCheckError(ValueError):
    pass


class PageWaitTimeout(BrowserCheckError):
    pass


class BrowserUnavailable(BrowserCheckError):
    pass


class BrowserAssertionMismatch(BrowserCheckError):
    def __init__(self, actual):
        super().__init__("观察结果与原卡验收条件不符")
        self.actual = actual


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise BrowserUnavailable("Chromium 页面验收超时")
    return seconds


def _chrome():
    candidates = (
        os.environ.get("CHROME_PATH"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "chromium",
        "chromium-browser",
        "google-chrome",
    )
    for candidate in candidates:
        if candidate and (binary := shutil.which(candidate)):
            return binary
        if candidate and candidate == os.environ.get("CHROME_PATH"):
            break
    raise BrowserUnavailable("未找到 Chromium，请在宿主设置 CHROME_PATH")


def _ready(process, profile, deadline):
    opener = build_opener(ProxyHandler({}))
    while monotonic() < deadline:
        if process.poll() is not None:
            raise BrowserUnavailable(
                f"Chromium 在 CDP 就绪前退出（{process.returncode}）"
            )
        try:
            port, endpoint = (profile / "DevToolsActivePort").read_text().splitlines()
            if not port.isdecimal() or not endpoint.startswith("/devtools/browser/"):
                raise ValueError("invalid DevToolsActivePort")
            with opener.open(
                f"http://127.0.0.1:{port}/json/version", timeout=0.25
            ) as response:
                target = f"ws://127.0.0.1:{port}{endpoint}"
                if json.load(response).get("webSocketDebuggerUrl") == target:
                    return target
        except (OSError, ValueError):
            pass
        sleep(0.05)
    raise BrowserUnavailable("Chromium 的 IPv4 CDP 端点未在 10 秒内就绪")


@contextmanager
def _chromium(deadline, evidence):
    with TemporaryDirectory(prefix="autoloop-chromium-") as directory:
        profile = Path(directory)
        with (evidence / "chromium.log").open("wb") as log:
            process = subprocess.Popen(
                [
                    _chrome(),
                    "--headless",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-networking",
                    "--disable-extensions",
                    "--remote-debugging-address=127.0.0.1",
                    "--remote-debugging-port=0",
                    f"--user-data-dir={profile}",
                    "about:blank",
                ],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
            try:
                ready = min(deadline, monotonic() + 10)
                target = _ready(process, profile, ready)
                try:
                    ws = connect(
                        target,
                        proxy=None,
                        open_timeout=_remaining(ready),
                        close_timeout=0.2,
                        max_size=25_000_000,
                    )
                    with ws:
                        cdp = _CDP(ws, ready)
                        cdp.call("Browser.getVersion")
                        cdp.deadline = deadline
                        yield cdp
                except (OSError, TimeoutError, WebSocketException) as exc:
                    raise BrowserUnavailable(
                        f"Chromium CDP 连接中断（{type(exc).__name__}）"
                    ) from exc
            finally:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
                finally:
                    # Descendants may still be alive after the main process exits.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        # Darwin may report EPERM for an exited process group.
                        if process.poll() is None:
                            process.kill()
                    process.wait()


class _CDP:
    def __init__(self, ws, deadline):
        self.ws = ws
        self.deadline = deadline
        self.counter = 0
        self.errors = {}

    def call(self, method, *, session=None, **params):
        _remaining(self.deadline)
        self.counter += 1
        request = {"id": self.counter, "method": method, "params": params}
        if session:
            request["sessionId"] = session
        self.ws.send(json.dumps(request))
        while True:
            message = json.loads(self.ws.recv(timeout=_remaining(self.deadline)))
            if message.get("id") == self.counter:
                if "error" in message:
                    raise BrowserCheckError(
                        f"Chromium CDP {method}: {message['error']['message']}"
                    )
                return message.get("result", {})
            if (errors := self.errors.get(message.get("sessionId"))) is None:
                continue
            event, data = message.get("method"), message.get("params", {})
            code = None
            if event == "Runtime.exceptionThrown":
                code = "uncaught_exception"
            elif event == "Runtime.consoleAPICalled" and data.get("type") == "error":
                code = "console_error"
            elif event == "Log.entryAdded" and data["entry"].get("level") == "error":
                code = "browser_log_error"
            if code:
                # Record the category without serializing page data or credentials.
                errors[code] = errors.get(code, 0) + 1


class Page:
    def __init__(self, cdp, session):
        self.cdp = cdp
        self.session = session

    def call(self, method, **params):
        return self.cdp.call(method, session=self.session, **params)

    def evaluate(self, expression):
        result = self.call(
            "Runtime.evaluate", expression=expression, returnByValue=True
        )
        if "exceptionDetails" in result:
            raise BrowserCheckError("Chromium 页面断言执行失败")
        return result["result"].get("value")

    def wait_for(self, expression, *, timeout=8):
        deadline = min(self.cdp.deadline, monotonic() + timeout)
        while monotonic() < deadline:
            if result := self.evaluate(expression):
                return result
            sleep(0.05)
        raise PageWaitTimeout("Chromium 页面未在期限内满足就绪条件或业务断言")


def run_browser_check(url, evidence, scenario, *, matches=None):
    """Run a host-defined scenario in both viewports and capture its artifacts."""
    target = urlsplit(url)
    if target.scheme not in ("http", "https") or not target.hostname or target.username:
        raise BrowserCheckError("浏览器验收需要 HTTP(S) 页面地址")
    started = monotonic()
    evidence = Path(evidence)
    evidence.mkdir(mode=0o700, parents=True, exist_ok=False)
    receipt = {"viewports": {}}
    try:
        with _chromium(started + 27, evidence) as cdp:
            for name, (width, height) in VIEWPORTS.items():
                context = cdp.call("Target.createBrowserContext")["browserContextId"]
                target_id = cdp.call(
                    "Target.createTarget", url="about:blank", browserContextId=context
                )["targetId"]
                session = cdp.call(
                    "Target.attachToTarget", targetId=target_id, flatten=True
                )["sessionId"]
                errors = cdp.errors[session] = {}
                page = Page(cdp, session)
                page.call("Page.enable")
                page.call("Runtime.enable")
                page.call("Log.enable")
                page.call(
                    "Emulation.setDeviceMetricsOverride",
                    width=width,
                    height=height,
                    deviceScaleFactor=1,
                    mobile=name == "mobile",
                )
                page.call(
                    "Emulation.setTouchEmulationEnabled", enabled=name == "mobile"
                )
                navigation = page.call("Page.navigate", url=url)
                if navigation.get("errorText"):
                    raise BrowserUnavailable(
                        f"Chromium 页面导航失败：{navigation['errorText']}"
                    )
                page.wait_for(
                    "location.href !== 'about:blank' && document.readyState === 'complete'"
                )
                if page.evaluate("location.href") != url:
                    raise BrowserCheckError("浏览器实际页面与指定目标不符")
                observed = scenario(page)
                image = page.call(
                    "Page.captureScreenshot", format="png", captureBeyondViewport=False
                )
                screenshot = evidence / f"{name}.png"
                screenshot.write_bytes(base64.b64decode(image["data"], validate=True))
                cdp.call("Target.disposeBrowserContext", browserContextId=context)
                receipt["viewports"][name] = {
                    "observed": observed,
                    "screenshot": str(screenshot),
                    "width": width,
                    "height": height,
                    "console_errors": errors,
                }
        if any(view["console_errors"] for view in receipt["viewports"].values()):
            raise BrowserCheckError(CONSOLE_ERROR)
        if matches:
            for view in receipt["viewports"].values():
                if not matches(view["observed"]):
                    raise BrowserAssertionMismatch(view["observed"])
        receipt["status"] = "passed"
    except (BrowserCheckError, OSError) as exc:
        receipt.update(status="failed", reason=str(exc))
        raise
    finally:
        receipt["elapsed_seconds"] = round(monotonic() - started, 3)
        (evidence / "receipt.json").write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2)
        )
    return receipt


def observe_browser(check, evidence):
    expected = check["expected"]
    read = (
        "document.title"
        if check["field"] == "title"
        else "document.body?.innerText ?? ''"
    )
    literal = json.dumps(expected)
    matches = (
        "typeof expected === 'string' && value.includes(expected)"
        if check["operator"] == "contains"
        else "value === expected"
    )

    def scenario(page):
        try:
            return page.wait_for(
                f"(() => {{ const value = {read}, expected = {literal}; "
                f"return ({matches}) ? {{value: expected}} : null; }})()"
            )["value"]
        except PageWaitTimeout:
            actual = page.evaluate(read)
            if not isinstance(actual, str) or not actual.strip():
                raise BrowserUnavailable("浏览器没有返回页面读数") from None
            return actual[:max(512, len(expected) + 1)]

    def matches_expected(value):
        return expected in value if check["operator"] == "contains" else expected == value

    result = run_browser_check(check["target"], evidence, scenario, matches=matches_expected)
    return result["viewports"]["desktop"]["observed"]


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("evidence", type=Path)
    parser.add_argument("expected")
    parser.add_argument(
        "--field", choices=("title", "visibleText"), default="visibleText"
    )
    parser.add_argument(
        "--operator", choices=("equals", "contains"), default="contains"
    )
    args = parser.parse_args()
    try:
        observe_browser({**vars(args), "target": args.url}, args.evidence)
    except BrowserCheckError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(args.evidence / "receipt.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
