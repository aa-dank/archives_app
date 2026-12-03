"""Location identity and transactional writes for uq_file_locations_path_ci.

Comparisons use the database's lower(), including bound values. Callers own
commits, rollbacks, task progress, and any filesystem I/O.
"""

import os
from datetime import datetime

from sqlalchemy import String, func, literal, select, true, union_all
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from archives_application.models import FileLocationModel, FileModel


def canonical_directory(directory):
    """Validate a relative directory without changing case or meaningful spaces."""
    if not isinstance(directory, str) or "\0" in directory:
        raise ValueError("A non-NULL relative archive directory is required.")
    directory = directory.replace("\\", "/")
    if directory.startswith("/") or ":" in directory:
        raise ValueError("Archive directories must be relative to the archive root.")
    parts = directory.split("/")
    if ".." in parts:
        raise ValueError("Archive directories must not contain '..'.")
    return "/".join(part for part in parts if part not in {"", "."})


def validate_filename(filename):
    if (not isinstance(filename, str) or filename in {"", ".", ".."}
            or any(char in filename for char in "\\/\0")):
        raise ValueError("A nonempty filename without path separators is required.")
    return filename


def directory_from_app_path(app_path, archive_root):
    """Keep the Linux mount prefix unchanged; normalize only the relative path."""
    path = os.fspath(app_path)
    if ".." in path.replace("\\", "/").split("/"):
        raise ValueError("Archive paths must not contain '..'.")
    root = os.path.abspath(archive_root)
    absolute = os.path.abspath(path)
    if os.path.commonpath([root, absolute]) != root:
        raise ValueError("Path is outside the archive root.")
    return canonical_directory(os.path.relpath(absolute, root))


def location_from_app_path(app_path, archive_root):
    directory_from_app_path(app_path, archive_root)
    return (directory_from_app_path(os.path.dirname(app_path), archive_root),
            validate_filename(os.path.basename(app_path)))


def _lower_value(value):
    return func.lower(literal(value, type_=String))


def location_predicate(directory, filename):
    return (
        (func.lower(FileLocationModel.file_server_directories)
         == _lower_value(canonical_directory(directory)))
        & (func.lower(FileLocationModel.filename) == _lower_value(validate_filename(filename)))
    )


def directory_predicate(directory, recursively=True):
    directory = canonical_directory(directory)
    if not directory:
        if recursively:
            return true()
        column = FileLocationModel.file_server_directories
        return (column == "") | column.is_(None)
    column = func.lower(FileLocationModel.file_server_directories)
    exact = column == _lower_value(directory)
    if not recursively:
        return exact
    # Escape before lower() so %, _ and backslashes remain literal.
    escaped = directory.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return exact | column.like(_lower_value(escaped + "/%"), escape="\\")


def database_lower(db, values):
    """Normalize bounded batches in SQL rather than assume Python Unicode parity."""
    values = list(dict.fromkeys(values))
    result = {}
    for start in range(0, len(values), 200):
        statements = [select(literal(value).label("value"), _lower_value(value).label("key"))
                      for value in values[start:start + 200]]
        statement = union_all(*statements) if len(statements) > 1 else statements[0]
        result.update(db.session.execute(statement).all())
    return result


def _insert(db, model):
    dialect = db.session.get_bind().dialect.name
    if dialect == "postgresql":
        return pg_insert(model)
    if dialect == "sqlite":
        # Offline fixtures use the same expression index. PostgreSQL owns the
        # production comparison/collation and concurrency contract.
        return sqlite_insert(model)
    raise RuntimeError(f"Unsupported file-location database dialect: {dialect}")


def write_verified_file(db, filepath, archive_root, file_hash, file_size,
                        *, cleanup_displaced=False):
    """Insert or update a verified path, keeping its ID; do not commit.

    Insert-if-absent with the expression conflict target, followed by a locked
    update, gives accurate counters and access to the displaced content ID.
    Concurrent inserts cannot bypass the index or abort the outer transaction.
    The daily scrape retains historical content; queued indexing keeps its
    existing last-location cleanup/active-restriction retention policy.
    """
    directory, filename = location_from_app_path(filepath, archive_root)
    file = db.session.query(FileModel).filter_by(hash=file_hash).first()
    file_added = False
    if file is None:
        file_id = db.session.execute(
            _insert(db, FileModel).values(hash=file_hash, size=file_size,
                                         extension=filename.split(".")[-1].lower())
            .on_conflict_do_nothing(index_elements=[FileModel.hash])
            .returning(FileModel.id)
        ).scalar_one_or_none()
        file_added = file_id is not None
        file = db.session.query(FileModel).filter_by(hash=file_hash).one()

    now = datetime.now()
    query = db.session.query(FileLocationModel).filter(location_predicate(directory, filename))
    location_added = False
    # A conflicting writer may delete the row before our SELECT can lock it.
    # Retry that short insert/select window, never silently lose an observation.
    for _ in range(3):
        location = query.populate_existing().with_for_update().first()
        if location is not None:
            break
        location_id = db.session.execute(
            _insert(db, FileLocationModel).values(
                file_id=file.id, file_server_directories=directory, filename=filename,
                existence_confirmed=now, hash_confirmed=now)
            .on_conflict_do_nothing(index_elements=[
                func.lower(FileLocationModel.file_server_directories),
                func.lower(FileLocationModel.filename)])
            .returning(FileLocationModel.id)
        ).scalar_one_or_none()
        if location_id is not None:
            location = db.session.get(FileLocationModel, location_id)
            location_added = True
            break
    else:
        raise RuntimeError("Location changed repeatedly during indexing; retry the task.")

    previous_file_id = location.file_id
    changed = previous_file_id != file.id
    location.file_id = file.id
    location.file_server_directories = directory
    location.filename = filename
    location.existence_confirmed = now
    location.hash_confirmed = now
    db.session.flush()
    if changed and cleanup_displaced:
        previous = db.session.get(FileModel, previous_file_id)
        if previous is not None:
            previous.cleanup_if_unlocated()
    return {"file_id": file.id, "location_id": location.id,
            "Files Added": int(file_added), "File Locations Added": int(location_added),
            "File Locations Updated": int(changed), "Files Confirmed": int(not location_added)}


def relocate_location(db, location_id, directory, filename):
    """Move a location, preserving its ID and hash verification; do not commit."""
    directory, filename = canonical_directory(directory), validate_filename(filename)
    for _ in range(3):
        source = db.session.query(FileLocationModel).filter_by(id=location_id).populate_existing().with_for_update().first()
        if source is None:
            return {"location_entries_effected": 0, "files_entries_effected": 0}
        try:
            with db.session.begin_nested():
                destination = db.session.query(FileLocationModel).filter(
                    location_predicate(directory, filename)).populate_existing().with_for_update().first()
                removed_location = removed_file = False
                # A capitalization-only change resolves to the source itself.
                if destination is not None and destination.id != source.id:
                    outcome = destination.remove_from_db()
                    removed_location = outcome["location_removed"]
                    removed_file = outcome["file_removed"]
                source.file_server_directories = directory
                source.filename = filename
                source.existence_confirmed = datetime.now()
                db.session.flush()
            return {"location_entries_effected": 1 + int(removed_location),
                    "files_entries_effected": int(removed_file)}
        except IntegrityError as error:
            # Only retry an intervening insert at this path; other failures
            # retain their original cause and are rolled back by the task.
            constraint = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
            if constraint != "uq_file_locations_path_ci" and "uq_file_locations_path_ci" not in str(error.orig):
                raise
    raise RuntimeError("Destination changed repeatedly during reconciliation; retry the task.")
