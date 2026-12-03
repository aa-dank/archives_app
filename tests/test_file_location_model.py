"""Location identity belongs to the model; filesystem conversion stays in utils."""

from datetime import datetime

import pytest
from sqlalchemy import event, text

from archives_application import create_app, db, utils
from archives_application.models import ArchivedFileModel, FileLocationModel, FileModel, UserModel


class TestConfig:
    SECRET_KEY = "location-model-test"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    GOOGLE_CLIENT_ID = "location-model-test"
    KEY_VALUE_STORE_URL = "redis://localhost:6379/0"


@pytest.fixture
def app(tmp_path, create_file_content_tables):
    """Provide an isolated SQLite app with the location/lifecycle test schema.

    Args:
        tmp_path: Pytest temporary directory used as the archive root.
        create_file_content_tables: Fixture callback creating SQLite
            equivalents of the content dependency tables.

    Yields:
        A Flask app under its active context. Tables include the location
        expression index, but tests make no live PostgreSQL/SMB assertion.

    Notes:
        The session is removed and the in-memory engine disposed at teardown.
    """
    app = create_app(TestConfig)
    app.config["ARCHIVES_LOCATION"] = str(tmp_path)
    with app.app_context():
        for model in (UserModel, FileModel, FileLocationModel, ArchivedFileModel):
            model.__table__.create(db.engine)
        create_file_content_tables()
        yield app
        db.session.remove()
        db.engine.dispose()


def record(directory="Project", filename="Plan.pdf", digest="a"):
    """Commit one synthetic verified observation for model tests.

    Args:
        directory: Archive-relative directory passed to record_verified().
        filename: Filename whose case and spelling should be stored.
        digest: Test seed repeated forty times to form a synthetic hash.

    Returns:
        A (location, counters) tuple containing the persisted model and
        the model writer's result dictionary.

    Notes:
        Uses the active app fixture/session. It commits but does not create
        a filesystem file or calculate a real content hash.
    """
    result = FileLocationModel.record_verified(directory, filename, digest * 40, 7)
    db.session.commit()
    return db.session.get(FileLocationModel, result["location_id"]), result


def test_case_variants_update_the_same_location_and_counters(app):
    """Verify case variants preserve one location ID and report an existing path."""
    original, _ = record()
    variant, result = record("PROJECT", "PLAN.PDF")
    assert variant.id == original.id
    assert (variant.file_server_directories, variant.filename) == ("PROJECT", "PLAN.PDF")
    assert result["File Locations Added"] == result["Files Added"] == 0
    assert result["Files Confirmed"] == 1
    assert FileLocationModel.query.count() == FileModel.query.count() == 1


def test_content_replacement_keeps_location_id_and_daily_history(app):
    """Verify daily-style replacement changes content while retaining location ID/history."""
    original, _ = record()
    location_id, old_file_id = original.id, original.file_id
    changed, result = record("PROJECT", "Plan.pdf", "b")
    assert changed.id == location_id and changed.file_id != old_file_id
    assert result["File Locations Updated"] == 1
    assert db.session.get(FileModel, old_file_id) is not None


def test_conflicting_insert_updates_existing_content_and_counts(app):
    """Verify an insert conflict still records the new observation and accurate counters."""
    old_file, _ = FileModel.get_or_create("b" * 40, 7, "pdf")
    old_file_id = old_file.id
    db.session.commit()
    inserted = {}

    def insert_conflicting_path(connection, cursor, statement, parameters, context, executemany):
        """Inject a path conflict through SQLAlchemy's before_cursor_execute hook.

        Uses the supplied connection immediately before the original location
        INSERT. Other arguments are the standard SQLAlchemy event metadata.
        Records the injected row ID for assertions and returns None.
        """
        if statement.startswith("INSERT INTO file_locations ") and not inserted:
            # Inject a conflicting observation after the lookup. This exercises
            # conflict handling, not PostgreSQL cross-transaction concurrency.
            # The injected INSERT fires this hook too: mark it before executing SQL.
            inserted["pending"] = True
            inserted["id"] = connection.execute(text(
                "INSERT INTO file_locations (file_id, file_server_directories, filename) "
                "VALUES (:file_id, 'PROJECT', 'PLAN.PDF')"
            ), {"file_id": old_file_id}).lastrowid

    event.listen(db.engine, "before_cursor_execute", insert_conflicting_path)
    try:
        location, result = record()
    finally:
        event.remove(db.engine, "before_cursor_execute", insert_conflicting_path)
    assert location.id == inserted["id"] and location.file_id != old_file_id
    assert result["File Locations Added"] == 0 and result["File Locations Updated"] == 1
    assert FileLocationModel.query.count() == 1


def test_case_only_relocation_never_removes_the_source(app, monkeypatch):
    """Verify a case-only rename updates spelling without removal or rehash confirmation."""
    location, _ = record()
    verified = datetime(2020, 1, 1)
    location.hash_confirmed = verified
    db.session.commit()

    def unexpected_removal(self):
        """Fail immediately if case-only relocation calls the model removal method."""
        pytest.fail("A case-only rename must not delete its own location.")

    monkeypatch.setattr(FileLocationModel, "remove_from_db", unexpected_removal)
    changes = location.relocate_to("PROJECT", "PLAN.PDF")
    db.session.commit()
    assert location.hash_confirmed == verified
    assert FileLocationModel.query.one().id == location.id
    assert changes == {"location_entries_effected": 1, "files_entries_effected": 0}


def test_relocation_failure_rolls_back_destination_cleanup(app):
    """Verify caller rollback restores destination cleanup after a source-update failure."""
    source, _ = record()
    destination, _ = record("Destination", digest="b")
    source_id, destination_id = source.id, destination.id
    destination_file_id = destination.file_id

    def fail_update(connection, cursor, statement, parameters, context, executemany):
        """Raise at location UPDATE through the before_cursor_execute event hook.

        Standard SQLAlchemy event arguments identify the statement. The injected
        RuntimeError occurs after destination cleanup so rollback must undo both.
        """
        if statement.startswith("UPDATE file_locations "):
            raise RuntimeError("injected relocation failure")

    event.listen(db.engine, "before_cursor_execute", fail_update)
    try:
        with pytest.raises(RuntimeError, match="injected"):
            source.relocate_to("DESTINATION", "PLAN.PDF")
        db.session.rollback()
    finally:
        event.remove(db.engine, "before_cursor_execute", fail_update)
    assert db.session.get(FileLocationModel, source_id).file_server_directories == "Project"
    assert db.session.get(FileLocationModel, destination_id).file_id == destination_file_id
    assert FileModel.query.count() == 2


@pytest.mark.parametrize("restricted", [False, True])
def test_relocation_replaces_destination_with_existing_retention_policy(app, restricted):
    """Verify relocation retains a restricted displaced identity and removes an unrestricted one."""
    source, _ = record()
    destination, _ = record("Destination", digest="b")
    source_id, destination_file_id = source.id, destination.file_id
    if restricted:
        destination.file.content_restricted_at = datetime(2020, 1, 1)
        db.session.commit()
    changes = source.relocate_to("DESTINATION", "PLAN.PDF")
    db.session.commit()
    assert FileLocationModel.query.one().id == source_id
    assert (db.session.get(FileModel, destination_file_id) is not None) == restricted
    assert changes["files_entries_effected"] == int(not restricted)


def test_indexed_names_preserve_candidate_spelling_and_handle_large_directories(app):
    """Verify bounded discovery returns original candidate spellings without wildcard leakage."""
    record("A_%", "Plan.PDF")
    candidates = [f"unused-{index}.pdf" for index in range(502)] + ["plan.pdf", "PLAN.pdf"]
    assert FileLocationModel.indexed_filenames("a_%", candidates) == {"plan.pdf", "PLAN.pdf"}
    assert FileLocationModel.indexed_filenames("A-other", candidates) == set()
    assert FileLocationModel.indexed_filenames("A_%", []) == set()


def test_discovery_uses_database_case_rules_for_both_paths_and_names(app):
    """Verify discovery follows synthetic SQL case rules that differ from Python lower()."""
    # Simulate database case rules that differ from Python's lower(). No live
    # PostgreSQL/locale assertion is made by this SQLite regression.
    def database_case_rule(value):
        """Return NULL unchanged or apply the synthetic SQL lowercase rule.

        Args:
            value: String or None supplied by SQLite's lower() callback.

        Returns:
            None for SQL NULL; otherwise a string mapping capital I to dotless
            lowercase i before applying Python lower() to the remaining text.
        """
        if value is None:
            return None
        return value.replace("I", "ı").lower()

    connection = db.session.connection().connection.driver_connection
    connection.create_function("lower", 1, database_case_rule, deterministic=True)
    record("I", "FILE.PDF")
    assert FileLocationModel.indexed_filenames("ı", ["fıle.pdf", "file.pdf"]) == {"fıle.pdf"}


def test_file_path_conversion_reuses_directory_validation(app, tmp_path):
    """Verify root files and meaningful directory spaces survive app-path conversion."""
    convert = utils.FileServerUtils.app_path_to_db_location
    assert convert(tmp_path / "Report.PDF", tmp_path) == ("", "Report.PDF")
    assert convert(tmp_path / "Project  Name" / "Plan.pdf", tmp_path) == ("Project  Name", "Plan.pdf")


@pytest.mark.parametrize("relative", ["../outside.pdf", "Project/../Plan.pdf", "bad:name.pdf", ".", ""])
def test_file_path_conversion_rejects_invalid_archive_locations(app, tmp_path, relative):
    """Verify traversal, empty filenames, and path syntax are rejected before indexing."""
    with pytest.raises(ValueError):
        # Preserve raw '..', '.', and trailing separators for validation.
        utils.FileServerUtils.app_path_to_db_location(str(tmp_path) + "/" + relative, tmp_path)
