from __future__ import annotations

from sqlalchemy import Connection


def _has_column(connection: Connection, table: str, column: str) -> bool:
    rows = connection.exec_driver_sql(f"PRAGMA table_info({table})")
    return column in {row[1] for row in rows}


def _add_work_item_module_key(connection: Connection) -> None:
    if not _has_column(connection, "work_items", "module_key"):
        connection.exec_driver_sql("ALTER TABLE work_items ADD COLUMN module_key VARCHAR(160)")


MIGRATIONS = [(1, _add_work_item_module_key)]


def apply_sqlite_migrations(connection: Connection) -> None:
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at DATETIME NOT NULL)"
    )
    applied = {row[0] for row in connection.exec_driver_sql("SELECT version FROM schema_migrations")}
    for version, migration in MIGRATIONS:
        if version in applied:
            continue
        migration(connection)
        connection.exec_driver_sql(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, CURRENT_TIMESTAMP)", (version,)
        )
