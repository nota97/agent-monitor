from sqlalchemy import create_engine

from database.migrations import apply_sqlite_migrations


def test_sqlite_migrations_add_work_item_fields_once():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE work_items (id TEXT PRIMARY KEY, status TEXT, completed_at DATETIME)")
        connection.exec_driver_sql("CREATE TABLE task_events (work_item_id TEXT, kind TEXT)")
        connection.exec_driver_sql("INSERT INTO work_items (id) VALUES ('old-item')")
        apply_sqlite_migrations(connection)
        apply_sqlite_migrations(connection)
        assert connection.exec_driver_sql("SELECT reviewer_enabled FROM work_items WHERE id = 'old-item'").scalar() == 1
        columns = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(work_items)")}
        versions = [row[0] for row in connection.exec_driver_sql("SELECT version FROM schema_migrations")]

    assert {"module_key", "mode", "work_package_path", "acceptance_matrix", "executor", "reviewer_enabled"}.issubset(columns)
    assert versions == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]


def test_sqlite_migrations_add_tooling_blocker_fields_to_legacy_table():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE work_items (id TEXT PRIMARY KEY, status TEXT, completed_at DATETIME)")
        connection.exec_driver_sql("CREATE TABLE task_events (work_item_id TEXT, kind TEXT)")
        connection.exec_driver_sql("""
            CREATE TABLE blockers (
                id TEXT PRIMARY KEY, work_item_id TEXT, run_id TEXT, request_id TEXT,
                method TEXT, title TEXT, message TEXT, options TEXT, status TEXT,
                response TEXT, created_at DATETIME, resolved_at DATETIME
            )
        """)
        apply_sqlite_migrations(connection)
        apply_sqlite_migrations(connection)
        columns = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(blockers)")}
    assert {"kind", "owner", "repair_task_id", "source_tool", "error_code", "resume_strategy", "failure_fingerprint", "failure_json"}.issubset(columns)


def test_legacy_codex_completions_without_manual_confirmation_move_to_review():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql("""
            CREATE TABLE work_items (
                id TEXT PRIMARY KEY, status TEXT, completed_at TEXT, mode TEXT, executor TEXT, session_id TEXT
            )
        """)
        connection.exec_driver_sql("CREATE TABLE task_events (work_item_id TEXT, kind TEXT)")
        connection.exec_driver_sql("""
            INSERT INTO work_items VALUES
                ('automatic', 'done', '2026-11-27', 'conversation', 'codex', 'native-thread'),
                ('approved', 'done', '2026-11-27', 'conversation', 'codex', 'approved-thread'),
                ('pi', 'done', '2026-11-27', 'investigate', 'pi', 'pi-thread')
        """)
        connection.exec_driver_sql("INSERT INTO task_events VALUES ('approved', 'conversation_completed')")
        apply_sqlite_migrations(connection)
        apply_sqlite_migrations(connection)
        result = connection.exec_driver_sql("SELECT id, status, completed_at, session_id FROM work_items ORDER BY id").all()
    assert result == [
        ("approved", "done", "2026-11-27", "approved-thread"),
        ("automatic", "review", None, "native-thread"),
        ("pi", "done", "2026-11-27", "pi-thread"),
    ]
