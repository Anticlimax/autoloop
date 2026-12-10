import argparse
import asyncio
import logging
from pathlib import Path

from mcp.server.stdio import stdio_server

from ..daemon.api import Commands
from ..daemon.local import private
from ..db.ledger import Ledger
from . import build_server


async def serve(commands: Commands):
    server = build_server(commands)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def main():
    args = argparse.ArgumentParser(prog="autoloop-mcp")
    args.add_argument("--state", required=True, type=Path)
    args.add_argument("--project", required=True)
    args.add_argument("--approver", help="仅由运行 stdio 的本机宿主绑定的审批者")
    options = args.parse_args()
    state = private(options.state.expanduser().absolute())
    ledger = state / "ledger.sqlite3"
    if not ledger.is_file():
        args.error("initialize the local ledger first")
    commands = Commands(Ledger(ledger), options.project, approver=options.approver)
    commands._project()
    # The SDK may include unvalidated request data in diagnostics.
    logging.disable(logging.CRITICAL)
    asyncio.run(serve(commands))


if __name__ == "__main__":
    main()
