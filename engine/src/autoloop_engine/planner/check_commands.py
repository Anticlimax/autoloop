"""Keep project command argv intact and resolve tools in the reviewed checkout."""

import os
import re
import shutil
from pathlib import Path

_PYTEST_PREFIX = (
    "run", "--no-project", "--offline", "--with-editable", ".", "--with",
    "pytest>=8,<10", "python", "-m", "pytest", "-q",
)
_TEST_SEGMENT = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
_PYTEST_FILE = re.compile(rf"tests/(?:{_TEST_SEGMENT}/)*test_{_TEST_SEGMENT}\.py")
_VP_FILE = re.compile(rf"apps/(?:server|web)/(?:{_TEST_SEGMENT}/)*{_TEST_SEGMENT}\.test\.tsx?")
_SELECTION = re.compile(r"[A-Za-z0-9_ ()-]{1,160}")
_RULES = frozenset({"pytest", "vp"})


def _rules_usable(rules):
    return not (not isinstance(rules, dict) or rules.keys() - _RULES
                or any(not isinstance(path, str) or not Path(path).is_absolute()
                       or not path.isprintable() or ".." in Path(path).parts for path in rules.values()))


def validate_rules(rules):
    """Reject malformed rule registration. Never called while dispatching a card."""
    if not _rules_usable(rules):
        raise ValueError("项目检查规则须登记 pytest 或 vp 的绝对可执行路径")


def validate_rule_runtimes(runtimes, rules):
    if (not isinstance(runtimes, dict) or not runtimes.keys() <= rules.keys()
            or any(not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,95}", name)
                   for name in runtimes.values())):
        raise ValueError("检查运行环境必须是已登记规则对应的宿主工具包版本")


def _test_files(args, pattern):
    return 1 <= len(args) <= 40 and all(pattern.fullmatch(arg) for arg in args)


def resolve_rule(project, argv):
    """Map a card command onto a registered rule.

    An unusable rule set resolves to None instead of raising: command resolution
    is advisory and must never stop a card from being dispatched or executed.
    """
    if not argv or not all(isinstance(arg, str) for arg in argv):
        return None
    rules = project.get("panel_check_rules", {})
    if not _rules_usable(rules):
        return None
    command, *args = argv
    if (exe := rules.get("pytest")) and command in ("uv", exe):
        if tuple(args[:len(_PYTEST_PREFIX)]) != _PYTEST_PREFIX:
            return None
        selectors = args[len(_PYTEST_PREFIX):]
        if len(selectors) >= 3 and selectors[-2] == "-k":
            if not _SELECTION.fullmatch(selectors[-1]):
                return None
            selectors = selectors[:-2]
        if _test_files(selectors, _PYTEST_FILE):
            return (exe, *args)
    if (exe := rules.get("vp")) and command in ("vp", exe):
        if (args[:2] == ["test", "run"] and _test_files(args[2:], _VP_FILE)
                or args in (["run", "--filter", "@t3tools/web", "typecheck"],
                            ["run", "--filter", "@t3tools/web", "build"])):
            return (exe, *args)
    return None


def resolve_check(argv):
    """Validate the argv shape. Runtime bindings are applied only at execution."""
    if (isinstance(argv, (list, tuple)) and argv and argv[0]
            and all(isinstance(arg, str) and "\0" not in arg for arg in argv)):
        return tuple(argv)
    return None


def local_command_path(checkout, inherited, repo=None):
    roots = dict.fromkeys(Path(root) for root in (checkout, repo) if root)
    bins = [str(root / subdir) for root in roots for subdir in ("node_modules/.bin", ".venv/bin")]
    return os.pathsep.join([*bins, inherited])


def candidate_executable(checkout, name, *, search_path=None):
    root = Path(checkout).resolve(strict=True)
    if "/" in name:
        executable = root / name
    else:
        path = local_command_path(root, "").rstrip(os.pathsep) if search_path is None else search_path
        local = shutil.which(name, path=path)
        if not local:
            raise FileNotFoundError(f"candidate tool is missing: {name}")
        executable = Path(local)
    target = executable.resolve(strict=True)
    if search_path is None and not target.is_relative_to(root):
        raise PermissionError("candidate script is outside the reviewed tree")
    # Virtual environment launchers need their lexical location to find pyvenv.cfg.
    return executable


def project_argv(argv, checkout, repo):
    """Rebase repository paths, including env assignments, without interpreting shell text."""
    if not repo:
        return tuple(argv)
    root = Path(repo).resolve()
    aliases = {str(root), str(Path(repo).absolute())}

    def relocate(value):
        for alias in aliases:
            if value == alias or value.startswith(alias + "/"):
                return str(checkout) + value[len(alias):]
        return value

    result = []
    for arg in argv:
        option, equals, value = arg.partition("=")
        if equals and (option.startswith("-") or re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", option)):
            if option in {"PATH", "PYTHONPATH", "NODE_PATH"}:
                value = os.pathsep.join(map(relocate, value.split(os.pathsep)))
            else:
                value = relocate(value)
            arg = option + equals + value
        result.append(relocate(arg))
    return tuple(result)


def command_program(argv):
    """Locate the executable and PATH selected by the env wrapper."""
    if argv[0] not in ("env", "/usr/bin/env"):
        return argv[0], None
    args = iter(argv[1:])
    path = None
    for arg in args:
        if arg in ("-u", "--unset", "-C", "--chdir"):
            next(args, None)
        elif arg in ("-S", "--split-string") or arg.startswith("--split-string="):
            # Let env interpret the string. AutoLoop does not expand it.
            break
        elif arg.startswith("PATH="):
            path = arg.removeprefix("PATH=")
        elif not arg.startswith("-") and "=" not in arg:
            return arg, path
    return argv[0], path
