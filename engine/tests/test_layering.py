import ast
import subprocess
import sys
from importlib.util import resolve_name
from pathlib import Path

import autoloop_engine


def test_workspace_runs_and_live_test_do_not_reference_web_api():
    root = Path(autoloop_engine.__file__).parent
    for layer in ("workspace_runs", "live_test"):
        for path in (root / layer).rglob("*.py"):
            package = ".".join(("autoloop_engine", *path.parent.relative_to(root).parts))
            for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    module = resolve_name("." * node.level + (node.module or ""), package)
                    names = [module, *(f"{module}.{alias.name}" for alias in node.names)]
                else:
                    continue
                assert all(name != "autoloop_engine.web_api" and not name.startswith("autoloop_engine.web_api.")
                           for name in names), (path, node.lineno, names)


def test_live_readback_imports_without_loading_web_api():
    subprocess.run([sys.executable, "-c", """
import sys

from autoloop_engine.live_test import readback
from autoloop_engine.workspace_runs import service

assert not any(name == 'autoloop_engine.web_api' or name.startswith('autoloop_engine.web_api.')
               for name in sys.modules)
"""], check=True)
