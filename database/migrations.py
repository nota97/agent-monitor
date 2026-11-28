from __future__ import annotations

from sqlalchemy import Connection


def _has_column(connection: Connection, table: str, column: str) -> bool:
    rows = connection.exec_driver_sql(f"PRAGMA table_info({table})")
    return column in {row[1] for row in rows}


def _add_work_item_module_key(connection: Connection) -> None:
    if not _has_column(connection, "work_items", "module_key"):
        connection.exec_driver_sql("ALTER TABLE work_items ADD COLUMN module_key VARCHAR(160)")


def _add_work_item_mode_and_package_path(connection: Connection) -> None:
    if not _has_column(connection, "work_items", "mode"):
        connection.exec_driver_sql("ALTER TABLE work_items ADD COLUMN mode VARCHAR(20) NOT NULL DEFAULT 'investigate'")
    if not _has_column(connection, "work_items", "work_package_path"):
        connection.exec_driver_sql("ALTER TABLE work_items ADD COLUMN work_package_path TEXT")


def _add_work_item_acceptance_matrix(connection: Connection) -> None:
    if not _has_column(connection, "work_items", "acceptance_matrix"):
        connection.exec_driver_sql("ALTER TABLE work_items ADD COLUMN acceptance_matrix TEXT")


def _add_work_item_executor(connection: Connection) -> None:
    if not _has_column(connection, "work_items", "executor"):
        connection.exec_driver_sql("ALTER TABLE work_items ADD COLUMN executor VARCHAR(20) NOT NULL DEFAULT 'pi'")


def _add_work_item_reviewer_enabled(connection: Connection) -> None:
    if not _has_column(connection, "work_items", "reviewer_enabled"):
        connection.exec_driver_sql("ALTER TABLE work_items ADD COLUMN reviewer_enabled BOOLEAN NOT NULL DEFAULT 1")


def _review_auto_completed_codex_items(connection: Connection) -> None:
    connection.exec_driver_sql("""
        UPDATE work_items
        SET status = 'review', completed_at = NULL
        WHERE executor = 'codex' AND mode = 'conversation' AND status = 'done'
          AND NOT EXISTS (
              SELECT 1 FROM task_events
              WHERE work_item_id = work_items.id AND kind = 'conversation_completed'
          )
    """)


MIGRATIONS = [
    (1, _add_work_item_module_key),
    (2, _add_work_item_mode_and_package_path),
    (3, _add_work_item_acceptance_matrix),
    (4, _add_work_item_executor),
    (5, _add_work_item_reviewer_enabled),
    (6, _review_auto_completed_codex_items),
]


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
