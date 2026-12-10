"""Launch the authenticated system Codex with all model-accessible tools disabled."""

import re
import subprocess
import tomllib
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


@contextmanager
def authenticated_host(cache: Path, argv: tuple[str, ...]):
    config = Path.home() / ".codex" / "config.toml"
    mcp = tomllib.loads(config.read_text()).get("mcp_servers", {}) if config.is_file() else {}
    if any(not re.fullmatch(r"[a-zA-Z0-9_-]+", name) for name in mcp):
        raise PermissionError("cannot isolate configured MCP servers")
    overrides = (
        "-c", 'model_provider="openai"',
        "-c", 'features.multi_agent=false',
        "-c", 'mcp_servers={}',
        *(arg for name in mcp for arg in ("-c", f"mcp_servers.{name}.enabled=false")),
    )
    with TemporaryDirectory(prefix="native-", dir=cache) as directory:
        with subprocess.Popen(
            (*argv, *overrides), cwd=directory,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as process:
            try:
                yield process, directory
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
