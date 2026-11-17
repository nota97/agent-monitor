from sqlalchemy import create_engine

from database.migrations import apply_sqlite_migrations


def test_sqlite_migrations_add_work_item_fields_once():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE work_items (id TEXT PRIMARY KEY)")
        connection.exec_driver_sql("INSERT INTO work_items (id) VALUES ('old-item')")
        apply_sqlite_migrations(connection)
        apply_sqlite_migrations(connection)
        assert connection.exec_driver_sql("SELECT reviewer_enabled FROM work_items WHERE id = 'old-item'").scalar() == 1
        columns = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(work_items)")}
        versions = [row[0] for row in connection.exec_driver_sql("SELECT version FROM schema_migrations")]

    assert {"module_key", "mode", "work_package_path", "acceptance_matrix", "executor", "reviewer_enabled"}.issubset(columns)
    assert versions == [1, 2, 3, 4, 5]
