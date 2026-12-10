#!/usr/bin/env python3
"""Check the task columns against policy JSON in an existing SQLite ledger."""

import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from autoloop_engine.db.schema import TASK_COLUMNS, task_column_values


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path, help="path to an existing ledger")
    args = parser.parse_args()
    scanned = mismatches = 0
    try:
        uri = args.ledger.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
            missing = set(TASK_COLUMNS) - columns
            if missing:
                print(f"Missing task columns: {', '.join(sorted(missing))}", file=sys.stderr)
                return 2
            values = task_column_values("policy_override_json")
            comparisons = ", ".join(f'"{column}" IS NOT {value}' for column, value in values.items())
            for task_id, *flags in db.execute(f"SELECT id, {comparisons} FROM tasks ORDER BY id"):
                scanned += 1
                fields = [column for column, mismatch in zip(values, flags, strict=True) if mismatch]
                if fields:
                    mismatches += len(fields)
                    print(f"{task_id}: {', '.join(fields)}")
    except sqlite3.Error as error:
        print(f"Cannot check task columns: {error}", file=sys.stderr)
        return 2
    print(f"Checked {scanned} tasks; {mismatches} column mismatches.")
    return int(mismatches > 0)


if __name__ == "__main__":
    sys.exit(main())
