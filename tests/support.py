"""Shared test helpers. Standard library only, like everything else.

The one thing here is a way to inject a failure part-way through a
multi-statement write, so a test can assert that *nothing* landed rather
than half of it. That is the only way to pin an "it is one transaction"
claim: a two-commit implementation passes every test that only looks at
the happy path.
"""

import sqlite3
from typing import Any, Callable


class FailingConnection:
    """A sqlite3 connection wrapper that raises on one chosen `execute`.

    `fail_when(sql, parameters)` decides. Everything else -- including
    `executemany`, `commit` and `rollback` -- delegates to the real
    connection, so the test can read back what survived.
    """

    def __init__(
        self, conn: sqlite3.Connection, fail_when: Callable[[str, Any], bool]
    ) -> None:
        self._conn = conn
        self._fail_when = fail_when

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        if self._fail_when(sql, parameters):
            raise sqlite3.OperationalError("injected: disk I/O error")
        return self._conn.execute(sql, parameters)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def fail_on_state_key(key: str) -> Callable[[str, Any], bool]:
    """Reject the *write* of one `state` row, identified by its key.

    Matched on the upsert SQL as well as the key, so reads of the same key
    still succeed -- otherwise the injected failure would fire while the
    book is being loaded instead of while it is being saved.
    """

    def fail_when(sql: str, parameters: Any) -> bool:
        return "INSERT INTO state" in sql and bool(parameters) and parameters[0] == key

    return fail_when
