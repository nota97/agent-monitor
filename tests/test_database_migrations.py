from sqlalchemy import create_engine

from database.migrations import apply_sqlite_migrations


def test_sqlite_migrations_add_work_item_fields_once():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE work_items (id TEXT PRIMARY KEY)")
        apply_sqlite_migrations(connection)
        apply_sqlite_migrations(connection)
        columns = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(work_items)")}
        versions = [row[0] for row in connection.exec_driver_sql("SELECT version FROM schema_migrations")]

    assert {"module_key", "mode", "work_package_path", "acceptance_matrix", "executor"}.issubset(columns)
    assert versions == [1, 2, 3, 4]
