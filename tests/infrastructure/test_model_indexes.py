"""Keep model index metadata aligned with upstream Alembic migrations."""

from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex

from archives_application.models import FileLocationModel


def test_file_locations_parent_index_matches_migration_21d6b8f0a4c9():
    """Verify parent-lookup index metadata and PostgreSQL DDL match the upstream migration."""
    table = FileLocationModel.__table__
    indexes = [
        index for index in table.indexes
        if index.name == "ix_file_locations_file_id"
    ]

    assert len(indexes) == 1
    index = indexes[0]
    assert list(index.columns) == [table.c.file_id]
    assert index.unique is False
    assert index.dialect_options["postgresql"]["using"] == "btree"
    assert str(CreateIndex(index).compile(dialect=postgresql.dialect())) == (
        "CREATE INDEX ix_file_locations_file_id "
        "ON file_locations USING btree (file_id)"
    )


def test_file_locations_path_index_matches_migration_6f29a1c8d3e0():
    """Verify unique expression-index metadata and PostgreSQL DDL match the deployed index."""
    indexes = [index for index in FileLocationModel.__table__.indexes
               if index.name == "uq_file_locations_path_ci"]
    assert len(indexes) == 1
    index = indexes[0]
    assert index.unique is True
    assert index.dialect_options["postgresql"]["using"] == "btree"
    assert str(CreateIndex(index).compile(dialect=postgresql.dialect())) == (
        "CREATE UNIQUE INDEX uq_file_locations_path_ci "
        "ON file_locations USING btree (lower(file_server_directories), lower(filename))"
    )
