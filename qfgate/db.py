"""Connection housekeeping for long-running loops and background threads.

Django's own ``close_old_connections()`` closes a connection whose autocommit state differs from the settings,
which is the case inside ``transaction.atomic()``. Closing a connection in the middle of a transaction is never
right: on PostgreSQL every later query then fails with "the connection is closed" (SQLite's in-memory test
database ignores the close, which hid this locally). These wrappers do nothing while a transaction is open and
behave exactly like Django's otherwise.
"""

from __future__ import annotations

from django.db import close_old_connections as _django_close_old_connections
from django.db import connection, connections


def _in_transaction() -> bool:
    return any(c.in_atomic_block for c in connections.all(initialized_only=True))


def close_old_connections(**kwargs) -> None:
    """Drop stale / broken connections between units of work (never inside a transaction)."""
    if not _in_transaction():
        _django_close_old_connections(**kwargs)


def close_connection() -> None:
    """Close this thread's default connection when a background thread is done (never inside a transaction)."""
    if not connection.in_atomic_block:
        connection.close()
