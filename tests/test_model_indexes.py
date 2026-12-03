"""Keep model index metadata aligned with upstream Alembic migrations."""

from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex

from archives_application.models import FileLocationModel


def test_file_locations_parent_index_matches_migration_21d6b8f0a4c9():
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
