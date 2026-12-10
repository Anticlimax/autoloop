"""CLI entry points with no shared state, dispatch or activation arguments."""

import argparse
import json
import sys
from pathlib import Path
from subprocess import SubprocessError

from ..daemon.local import config
from ..db.ledger import Ledger
from ..onboarding import Registration, preflight
from ..tracker_sync import OrcaLinear, import_ledger, rehearse


def main(argv: list[str]) -> int:
    command, *arguments = argv
    parser = argparse.ArgumentParser(prog=f"autoloop {command}")
    actions = parser.add_subparsers(dest="action", required=True)
    if command == "onboarding":
        check = actions.add_parser(
            "preflight", help="检查项目接入与本机声明，不启动执行"
        )
        check.add_argument("--bindings", type=Path, required=True)
        check.add_argument("--settings", type=Path, required=True)
    else:
        trial = actions.add_parser("rehearse", help="只读 Linear 并回读一次性账本")
        trial.add_argument(
            "--orca", type=Path, required=True, help="本机 Orca CLI 绝对路径"
        )
        move = actions.add_parser("import", help="一次性导入已暂停的本地 Engine 账本")
        move.add_argument("--orca", type=Path, required=True)
        move.add_argument("--ledger", type=Path, required=True)

    args = parser.parse_args(arguments)
    try:
        if args.action == "preflight":
            registration = Registration.from_bindings(
                json.loads(args.bindings.read_text())
            )
            report = preflight(registration, config(args.settings))
        else:
            if not args.orca.is_absolute():
                raise ValueError("Orca CLI must use an absolute path")
            snapshot = OrcaLinear(args.orca).snapshot
            if args.action == "import":
                if not args.ledger.is_file():
                    raise ValueError("initialize and pause the Engine ledger first")
                report = import_ledger(Ledger(args.ledger), snapshot)
            else:
                report = rehearse(snapshot)
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
        SubprocessError,
    ) as exc:
        print(
            json.dumps({"error": type(exc).__name__, "stage": args.action}),
            file=sys.stderr,
        )
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0
