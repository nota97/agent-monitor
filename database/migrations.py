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


def _add_tooling_blocker_fields(connection: Connection) -> None:
    if connection.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'blockers'").scalar() != 1:
        return
    fields = {
        "kind": "VARCHAR(32) NOT NULL DEFAULT 'user_decision'",
        "owner": "VARCHAR(32) NOT NULL DEFAULT 'user'",
        "repair_task_id": "VARCHAR(32)",
        "source_tool": "VARCHAR(64)",
        "error_code": "VARCHAR(80)",
        "resume_strategy": "VARCHAR(32)",
        "failure_fingerprint": "VARCHAR(64)",
        "failure_json": "TEXT",
    }
    for column, definition in fields.items():
        if not _has_column(connection, "blockers", column):
            connection.exec_driver_sql(f"ALTER TABLE blockers ADD COLUMN {column} {definition}")


def _add_workbench_leases(connection: Connection) -> None:
    tables = {row[0] for row in connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "work_items" not in tables:
        return
    fields = {
        "state_version": "INTEGER NOT NULL DEFAULT 0",
        "lease_owner": "VARCHAR(100)",
        "lease_expires_at": "DATETIME",
        "heartbeat_at": "DATETIME",
    }
    for column, definition in fields.items():
        if not _has_column(connection, "work_items", column):
            connection.exec_driver_sql(f"ALTER TABLE work_items ADD COLUMN {column} {definition}")

    run_fields = {
        "runner_id": "VARCHAR(100)",
        "heartbeat_at": "DATETIME",
        "lease_expires_at": "DATETIME",
    }
    if "execution_runs" in tables:
        for column, definition in run_fields.items():
            if not _has_column(connection, "execution_runs", column):
                connection.exec_driver_sql(f"ALTER TABLE execution_runs ADD COLUMN {column} {definition}")


def _create_runner_commands(connection: Connection) -> None:
    tables = {row[0] for row in connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "work_items" not in tables:
        return
    connection.exec_driver_sql(
        """
        CREATE TABLE IF NOT EXISTS runner_commands (
            id VARCHAR(32) PRIMARY KEY,
            work_item_id VARCHAR(32),
            command VARCHAR(40) NOT NULL,
            payload TEXT,
            status VARCHAR(20) NOT NULL DEFAULT 'queued',
            result TEXT,
            error TEXT,
            runner_id VARCHAR(100),
            created_at DATETIME NOT NULL,
            started_at DATETIME,
            ended_at DATETIME,
            FOREIGN KEY(work_item_id) REFERENCES work_items(id)
        )
        """
    )
    connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_runner_commands_status ON runner_commands(status)")
    connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_runner_commands_work_item_id ON runner_commands(work_item_id)")


def _add_legacy_task_work_item(connection: Connection) -> None:
    tables = {row[0] for row in connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "tasks" not in tables:
        return
    if _has_column(connection, "tasks", "work_item_id"):
        return
    connection.exec_driver_sql("ALTER TABLE tasks ADD COLUMN work_item_id VARCHAR(32)")
    connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_tasks_work_item_id ON tasks(work_item_id)")


MIGRATIONS = [
    (1, _add_work_item_module_key),
    (2, _add_work_item_mode_and_package_path),
    (3, _add_work_item_acceptance_matrix),
    (4, _add_work_item_executor),
    (5, _add_work_item_reviewer_enabled),
    (6, _review_auto_completed_codex_items),
    (7, _add_tooling_blocker_fields),
    (8, _add_workbench_leases),
    (9, _create_runner_commands),
    (10, _add_legacy_task_work_item),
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
