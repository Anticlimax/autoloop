"""Allocate project task numbers from the ledger's existing cards."""

import re
import sqlite3
from collections import Counter

_NUMBER = re.compile(r"([A-Z][A-Z0-9]{1,19})-[0-9]{3,8}")


def allocate_task_numbers(db: sqlite3.Connection, project_id: str, count: int) -> list[str]:
    """Choose numbers for inserts under the same ledger write transaction.

    Only inserted numbers are retained. Callers handling replays should use the
    returned numbers in order, consuming one for each new card.
    """
    if count == 0:
        return []
    numbers = [
        row[0] for row in db.execute("SELECT task_number FROM tasks WHERE project_id=?", (project_id,))
        if isinstance(row[0], str)
    ]
    prefixes = Counter(match[1] for number in numbers if (match := _NUMBER.fullmatch(number)))
    if prefixes:
        prefix = max(sorted(prefixes), key=prefixes.__getitem__)
    else:
        name = db.execute("SELECT name FROM projects WHERE id=?", (project_id,)).fetchone()[0]
        word = re.search(r"[A-Za-z][A-Za-z0-9]+", name)
        prefix = word[0].upper()[:20] if word else "TASK"

    start = max(
        (int(suffix) for number in numbers
         if (suffix := number.removeprefix(prefix + "-")) != number and suffix.isdecimal()),
        default=0,
    )
    return [f"{prefix}-{start + offset:03}" for offset in range(1, count + 1)]
