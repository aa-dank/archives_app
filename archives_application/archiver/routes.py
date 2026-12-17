# archives_application/archiver/routes.py

import datetime
import flask
import flask_sqlalchemy
import html
import io
import json
import os
import random
import secrets
import shutil
import traceback
import pandas as pd
from pathlib import PureWindowsPath
from datetime import timedelta, datetime
from flask_login import login_required, current_user
from sqlalchemy import and_, func, or_, text


# imports from this application
import archives_application.archiver.forms as archiver_forms
from archives_application.archiver import archive_search as archive_search_service
from archives_application.archiver import file_info as file_info_service
from archives_application.archiver.archival_file import ArchivalFile
from archives_application import utils
from archives_application.models import *
from archives_application import db, bcrypt


archiver = flask.Blueprint('archiver', __name__)


def create_inbox_preview(source_path: str, extension: str) -> str:
    """Create a uniquely named temporary preview and return its filesystem path."""
    preview_dir = utils.FlaskAppUtils.create_temp_filepath()
    preview_extension = '.png' if extension in {'pdf', 'tif', 'tiff'} else f'.{extension}'
    while True:
        preview_path = os.path.join(preview_dir, f'inbox_preview_{secrets.token_hex(24)}{preview_extension}')
        try:
            fd = os.open(preview_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
            os.close(fd)
            break
        except FileExistsError:
            continue
    try:
        if extension == 'pdf':
            utils.FilesUtils.pdf_preview_image(source_path, preview_dir, output_path=preview_path)
        elif extension in {'tif', 'tiff'}:
            utils.FilesUtils.convert_tiff(source_path, preview_dir, output_file_type='png', output_path=preview_path)
        else:
            shutil.copyfile(source_path, preview_path)
        return preview_path
    except Exception:
        try:
            os.remove(preview_path)
        except OSError:
            flask.current_app.logger.warning('Could not remove incomplete inbox preview', exc_info=True)
        raise

EXCLUDED_FILENAMES = ['Thumbs.db', 'thumbs.db', 'desktop.ini']
EXCLUDED_FILE_EXTENSIONS = ['DS_Store', '.ini', '.git']
FILE_INFO_API_PARAMETERS = {
    "file_hash",
    "user_path",
    "include_text",
    "include_user_paths",
}


def _file_info_api_error(status_code: int, message: str):
    """Return a consistent JSON error response for the file-information API."""
    return flask.jsonify({"error": message}), status_code


def _file_info_api_boolean_parameter(name: str) -> bool:
    """Parse one optional API boolean while rejecting repeated or malformed values."""
    values = flask.request.args.getlist(name)
    if not values:
        return False
    if len(values) != 1:
        raise file_info_service.FileInfoAPIValidationError(
            f"Query parameter '{name}' may appear only once."
        )
    try:
        return utils.FlaskAppUtils.retrieve_request_param(
            name,
            default_value=False,
            param_is_bool=True,
        )
    except utils.RequestParameterValidationError as error:
        raise file_info_service.FileInfoAPIValidationError(str(error)) from error


def _file_info_api_selector() -> tuple[str, str]:
    """Return the one required file selector from a validated request."""
    unknown_parameters = set(flask.request.args) - FILE_INFO_API_PARAMETERS
    if unknown_parameters:
        raise file_info_service.FileInfoAPIValidationError(
            f"Unsupported query parameter: {sorted(unknown_parameters)[0]}."
        )

    for name in FILE_INFO_API_PARAMETERS:
        if len(flask.request.args.getlist(name)) > 1:
            raise file_info_service.FileInfoAPIValidationError(
                f"Query parameter '{name}' may appear only once."
            )

    selectors = []
    for name in ("file_hash", "user_path"):
        values = flask.request.args.getlist(name)
        if values:
            value = values[0].strip()
            if not value:
                raise file_info_service.FileInfoAPIValidationError(
                    f"Query parameter '{name}' must not be empty."
                )
            selectors.append((name, value))

    if len(selectors) != 1:
        raise file_info_service.FileInfoAPIValidationError(
            "Exactly one of file_hash or user_path is required."
        )
    return selectors[0]


@archiver.route("/api/file_info", methods=["GET"])
def file_info_api():
    """Return authenticated JSON archive file information.

    ``GET /api/file_info`` is the programmatic counterpart to the HTML
    ``/file_info/<file_hash>`` page.  It identifies one canonical file and
    returns its metadata, all indexed locations, text-indexing status, and
    detected dates.  It is read-only: resolving a user path uses indexed
    database records only and never accesses the SMB/file server.

    Authentication:
        An active user is required.  A caller may use an authenticated
        application session or HTTP Basic credentials in the ``Authorization``
        header.  Basic credentials are an application user email and password;
        deployments must protect those requests with HTTPS.  Credentials are
        not accepted in query parameters.  Missing or invalid credentials
        return ``401``.

    Query parameters:
        Exactly one selector is required:

        - ``file_hash`` (string): Canonical ``files.hash`` value.
        - ``user_path`` (string): Complete user-facing Windows/UNC file path.
          URL-encode reserved URL characters such as ``#``, ``?``, and ``%``.

        The selectors are mutually exclusive.  ``user_path`` must be below the
        configured ``USER_ARCHIVES_LOCATION``.  It is normalized, rejects
        ``..`` components, and resolves case-insensitively against indexed
        ``file_locations`` directory/filename data.  A path that matches more
        than one canonical hash returns ``409`` rather than selecting one
        arbitrarily.

        Optional booleans accept case-insensitive ``true`` or ``false`` and
        default to ``false``:

        - ``include_text``: Add the complete stored
          ``file_contents.source_text`` as ``source_text``.  Default requests
          do not select or serialize this potentially large value. Suppressed
          files return ``source_text: null`` without retrieving their text.
        - ``include_user_paths``: Return each location's complete
          user-facing ``user_path``.  Otherwise each location contains a
          database-relative ``database_path``.  Both representations include
          ``filename``.

        Unknown, empty, repeated, or malformed parameters return ``400``.

    Response schema:
        A successful request returns ``200`` JSON with these top-level keys:

        ``file_hash``, ``size_bytes``, ``extension``, ``location_count``,
        ``locations``, ``text_status``, ``text_status_label``, ``text_length``,
        ``text_updated_at``, ``content_restricted_at``, and ``detected_dates``.  ``source_text`` appears
        only when ``include_text=true``; it is ``null`` when the file has no
        content row, its stored source text is null, or suppression is active.
        ``content_restricted_at`` is an ISO-8601 timestamp or null. The private
        restriction reason is not returned. Suppression preserves metadata,
        dates, and indexing status. A retained hash with no locations returns
        ``200`` with ``location_count: 0`` and ``locations: []``; a removed
        location's former user path returns ``404``.

        ``locations`` contains ``location_id``, ``filename``,
        ``existence_confirmed``, and ``hash_confirmed``, plus exactly one of
        ``database_path`` or ``user_path`` according to
        ``include_user_paths``.  ``detected_dates`` is chronological and uses
        ``{"date": "YYYY-MM-DD", "occurrences": integer}`` records.  Date
        mentions are extracted-text detections, not authoritative document or
        filesystem dates.  Timestamps are ISO-8601 strings and database nulls
        are JSON ``null``.

        Every successful response sends ``Cache-Control: private, no-store``
        because archive paths and source text can be sensitive.

    Errors:
        - ``400``: Invalid selector or query parameter, including a user path
          outside the configured archive root.
        - ``401``: Missing or invalid authentication.
        - ``404``: No file has the requested hash, or a valid user path is not
          indexed.
        - ``409``: A user path resolves to indexed locations for different
          canonical hashes.
        - ``500``: Unexpected lookup or serialization failure.
    """
    if utils.FlaskAppUtils.authenticate_active_api_user() is None:
        return _file_info_api_error(401, "Unauthorized.")

    try:
        selector_name, selector_value = _file_info_api_selector()
        include_text = _file_info_api_boolean_parameter("include_text")
        include_user_paths = _file_info_api_boolean_parameter("include_user_paths")
        file_hash = (
            selector_value
            if selector_name == "file_hash"
            else file_info_service.resolve_user_path_to_file_hash(
                path_value=selector_value,
                app=flask.current_app,
            )
        )
    except file_info_service.FileInfoAPIValidationError as error:
        return _file_info_api_error(400, str(error))
    except file_info_service.AmbiguousFileLocationError as error:
        return _file_info_api_error(409, str(error))

    if file_hash is None:
        return _file_info_api_error(404, "File not found.")

    try:
        api_data = file_info_service.get_file_info_api(
            file_hash=file_hash,
            app=flask.current_app,
            include_text=include_text,
            include_user_paths=include_user_paths,
        )
        if api_data is None:
            return _file_info_api_error(404, "File not found.")
        response = flask.jsonify(api_data)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except Exception:
        flask.current_app.logger.error("File information API request failed", exc_info=True)
        return _file_info_api_error(500, "Unable to retrieve file information.")


@archiver.route("/file_info/<file_hash>", methods=["GET"])
def file_info(file_hash):
    """Render public file metadata and an authenticated extracted-text window."""
    can_view_text = file_info_service.can_view_file_text(current_user)
    file_info_data = file_info_service.get_file_info(
        file_hash=file_hash,
        app=flask.current_app,
        include_text=can_view_text,
    )
    if file_info_data is None:
        flask.abort(404)

    response = flask.make_response(flask.render_template(
        "file_info.html",
        title=f"File Information: {file_info_data['display_filename']}",
        file_info=file_info_data,
        can_view_text=can_view_text,
        login_url=flask.url_for("users.choose_login", next=flask.request.full_path),
    ))
    if can_view_text:
        response.headers["Cache-Control"] = "private, no-store"
    return response

def get_user_handle():
    '''
    user's email handle without the rest of the address (eg dilbert.dogbert@ucsc.edu would return dilbert.dogbert)
    :return: string handle
    '''
    return current_user.email.split("@")[0]

def exclude_extensions(f_path, extensions_list=EXCLUDED_FILE_EXTENSIONS):
    """
    checks filepath to see if it is using excluded extensions
    """
    filename = utils.FileServerUtils.split_path(f_path)[-1].lower()
    return any([filename.endswith(ext.lower()) for ext in extensions_list])

def exclude_filenames(f_path, excluded_names=EXCLUDED_FILENAMES):
    """
    excludes files with certain names
    """
    filename = utils.FileServerUtils.split_path(f_path)[-1].lower()
    return any([filename == name.lower() for name in excluded_names])

def generate_filepaths_dataframe(df: pd.DataFrame, user_archives_location: str | None = None) -> pd.DataFrame:
    """
    Build location paths for archived-file results, optionally using the user mount.
    """
    # New df is only the columns we want, 'file_server_directories' and 'filename'
    df = df[['file_server_directories', 'filename']].copy()
    # New row  'filepath' which joins the directories and the filename
    if user_archives_location:
        df['filepath'] = df.apply(
            lambda row: utils.FileServerUtils.user_path_from_db_data(
                file_server_directories=row['file_server_directories'] or '',
                user_archives_location=user_archives_location,
                user_location_networked=user_archives_location.startswith('\\\\'),
                filename=row['filename'],
            ),
            axis=1,
        )
    else:
        df['filepath'] = df.apply(lambda row: (row['file_server_directories'] + "/" + row['filename']), axis=1)
    return df[['filepath']]


def find_indexed_file_by_path(filepath: str):
    """Return the exact indexed file matching ``filepath``, if any.

    The size and case-insensitive extension lookup uses the
    ``ix_files_size_lower_extension`` index to avoid reading and hashing files
    that cannot already be indexed. A full content hash remains the final,
    exact comparison whenever that inexpensive precheck finds a candidate.

    Extension extraction deliberately mirrors the existing file-indexing
    behavior. Normalizing extensionless-file handling is a separate change.
    """
    filename = utils.FileServerUtils.split_path(filepath)[-1]
    file_size = os.path.getsize(filepath)
    file_extension = filename.split('.')[-1].lower()

    size_and_extension_match = db.session.query(FileModel.id).filter(
        FileModel.size == file_size,
        func.lower(FileModel.extension) == file_extension,
    ).first()
    if not size_and_extension_match:
        return None

    file_hash = utils.FilesUtils.get_hash(filepath=filepath)
    return db.session.query(FileModel).filter(FileModel.hash == file_hash).first()

def inbox_batch_results(user_id, inbox_path, refresh=False):
    """Return this user's latest results and all active reservations for the inbox."""
    inbox_key = os.path.normpath(inbox_path).casefold()
    cache_key = (str(user_id), inbox_key)
    cache = flask.request.environ.setdefault('archives.inbox_batch_results', {})
    if not refresh and cache_key in cache:
        return cache[cache_key]
    owner = WorkerTaskModel.status_details['user_id'].as_string()
    inbox = WorkerTaskModel.status_details['inbox_key'].as_string()
    tasks = (db.session.query(WorkerTaskModel)
             .filter(WorkerTaskModel.function_name == 'batch_process_inbox_task',
                     or_(owner == str(user_id),
                         and_(inbox == inbox_key, WorkerTaskModel.status.in_(('queued', 'started')))))
             .populate_existing()
             .order_by(WorkerTaskModel.time_enqueued.desc(), WorkerTaskModel.id.desc()).all())
    results = {}
    for task in tasks:
        details = task.status_details or {}
        for filename, info in details.get('items_to_archived', {}).items():
            result = {'task_status': task.status, **info}
            if task.status in ('queued', 'started'):
                # Any live reservation takes precedence over a newer result.
                results[filename] = result
            else:
                results.setdefault(filename, result)
    cache[cache_key] = results
    return results


def inbox_batch_failures(filenames):
    """Explain the latest finished batch failure for files still in the inbox."""
    inbox_path = os.path.join(flask.current_app.config['ARCHIVIST_INBOX_LOCATION'], get_user_handle())
    results = inbox_batch_results(current_user.id, inbox_path)
    failures = {}
    for name in filenames:
        item = results.get(name, {})
        if item.get('task_status') in ('finished', 'failed') and not item.get('archived', False):
            identity = item.get('identity')
            if identity:
                try:
                    stat = os.stat(os.path.join(inbox_path, name))
                except OSError:
                    continue
                if identity != [stat.st_size, stat.st_mtime_ns]:
                    continue
            failures[name] = item.get('error') or 'The batch did not finish processing this file.'
    return failures


def get_current_user_inbox_files(include_enqueued=False, refresh_batches=False):
    """
    Returns a list of files in the inbox directory to be processed.
    """

    inbox_path = flask.current_app.config.get("ARCHIVIST_INBOX_LOCATION")
    user_inbox_path = os.path.join(inbox_path, get_user_handle())
    if not os.path.exists(user_inbox_path):
        return []

    # Retain the old session list for batches submitted before this deployment.
    user_enqueued_files = set(flask.session.get(current_user.email, {}).get('files_enqueued_in_batch', []))
    if not include_enqueued:
        user_enqueued_files.update(name for name, item in inbox_batch_results(current_user.id, user_inbox_path, refresh_batches).items()
                                   if item['task_status'] in ('queued', 'started'))
    inbox_contents = os.listdir(user_inbox_path)
    inbox_files = []
    for thing in inbox_contents:
        thing_path = os.path.join(user_inbox_path, thing)
        # only process files
        if not os.path.isfile(thing_path):
            continue
        
        # check if the file should be ignored based on exclusion rules
        if exclude_filenames(thing_path) or exclude_extensions(thing_path):
            continue
        
        # check if the file has already been enqueued for processing
        if not include_enqueued and thing in user_enqueued_files:
            continue

        inbox_files.append(thing)
    
    return inbox_files

def is_test_request():
    """
    Determines if the request is a test request.
    Usually test request are for testing tasks that would otherwise get enqueued for execution by worker process.
    """
    return (
        utils.FlaskAppUtils.retrieve_request_param(
            'test', default_value=False, param_is_bool=True
        )
        and utils.FlaskAppUtils.has_admin_role(current_user)
    )

def _normalize_user_path_for_compare(path_value: str) -> str:
    """
    Normalize a user-supplied path for safe comparisons (case-insensitive, no trailing separators).
    Uses Windows path semantics to match user input conventions.
    """
    if not path_value:
        return ''
    return str(PureWindowsPath(path_value)).rstrip('\\/').lower()

def _path_starts_with_user_mount(path_value: str, user_mount: str) -> bool:
    """
    Return True when path_value is at or under user_mount using Windows path semantics.
    """
    if not user_mount:
        return True
    if not path_value:
        return False

    path_parts = [p.rstrip('\\/').lower() for p in PureWindowsPath(path_value).parts if p not in ['\\', '/']]
    mount_parts = [p.rstrip('\\/').lower() for p in PureWindowsPath(user_mount).parts if p not in ['\\', '/']]
    if not mount_parts:
        return True
    if len(path_parts) < len(mount_parts):
        return False
    return path_parts[:len(mount_parts)] == mount_parts

def _format_bytes(byte_count: int) -> str:
    """
    Format a byte count into a human-readable string.
    """
    if byte_count is None:
        return "0 B"
    value = float(byte_count)
    for unit in ["B", "KB", "MB", "GB", "TB", "PB"]:
        if value < 1024.0 or unit == "PB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{int(byte_count)} B"

def _build_dir_contents_summary_df(user_path: str) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, dict]:
    """
    Build a summary dataframe for immediate children of the provided user path.
    Uses the database for aggregation and filesystem only for timestamps.
    """
    archives_location = flask.current_app.config.get('ARCHIVES_LOCATION')
    user_archives_location = flask.current_app.config.get('USER_ARCHIVES_LOCATION')

    if not _path_starts_with_user_mount(path_value=user_path, user_mount=user_archives_location):
        raise ValueError(f"Path must start with configured user mount point: {user_archives_location}")

    resolved_path = utils.FlaskAppUtils.user_path_to_app_path(path_from_user=user_path, app=flask.current_app)

    # Ensure the resolved path is a valid directory within the archives root.
    if not os.path.isdir(resolved_path):
        raise ValueError(f"Path is not a directory: {resolved_path}")

    archives_location_abs = os.path.abspath(archives_location)
    resolved_abs = os.path.abspath(resolved_path)
    if os.path.commonpath([archives_location_abs, resolved_abs]) != archives_location_abs:
        raise ValueError(f"Path is outside archives location: {resolved_path}")

    db_dir, db_dir_norm = utils.FileServerUtils.app_path_to_db_dir(resolved_path, archives_location_abs)

    locations_query = db.session.query(
        FileLocationModel.file_server_directories,
        FileLocationModel.filename,
        FileModel.hash,
        FileModel.size,
        FileContentModel.text_length
    ).join(FileModel, FileLocationModel.file_id == FileModel.id
    ).outerjoin(FileContentModel, FileModel.hash == FileContentModel.file_hash)

    # Fetch all rows under the directory prefix (single query per view).
    # Include both files directly in the target dir (exact match on db_dir) and files in subdirectories
    # (LIKE db_dir_norm%). Without the OR, files whose file_server_directories == db_dir (no trailing slash)
    # are silently excluded by the LIKE filter alone.
    locations_query = locations_query.filter(FileLocationModel.file_server_directories.isnot(None))
    if db_dir_norm:
        from sqlalchemy import or_ as _or
        locations_query = locations_query.filter(
            _or(
                FileLocationModel.file_server_directories == db_dir,
                FileLocationModel.file_server_directories.like(f"{db_dir_norm}%")
            )
        )

    # Note: folder counts and presence are derived solely from file rows; empty folders are not represented.
    aggregates = {}
    current_path_file_rows = []
    all_recursive_file_rows = []
    unique_descendant_dirs = set()
    total_files = 0
    total_size_bytes = 0

    for dir_path, filename, file_hash, size, text_length in locations_query:
        if not dir_path:
            continue
        dir_path = dir_path.replace('\\', '/')
        if db_dir_norm:
            if dir_path == db_dir:
                # File is directly in the target directory (stored without trailing slash).
                relative_tail = ''
            elif dir_path.startswith(db_dir_norm):
                relative_tail = dir_path[len(db_dir_norm):]
            else:
                continue
        else:
            relative_tail = dir_path

        file_size = int(size) if size else 0
        total_files += 1
        total_size_bytes += file_size

        file_directory_user_path = user_path if relative_tail == '' else str(PureWindowsPath(user_path) / relative_tail)
        file_full_user_path = str(PureWindowsPath(file_directory_user_path) / filename) if filename else file_directory_user_path
        all_recursive_file_rows.append({
            "Directory": file_directory_user_path,
            "Filename": filename,
            "File Path": file_full_user_path,
            "Size": _format_bytes(file_size),
            "Size Bytes": file_size,
            "Extracted Text Length (characters)": text_length if text_length is not None else "",
        })

        if relative_tail == '':
            if not filename:
                continue
            current_path_file_rows.append({
                "Filename": filename,
                "Size": _format_bytes(file_size),
                "Extracted Text Length (characters)": text_length if text_length is not None else "",
                "_file_hash": file_hash,
                "_size_bytes": file_size,
            })
            continue

        child_dir = relative_tail.split('/')[0]
        unique_descendant_dirs.add(relative_tail)
        depth_segments = relative_tail.split('/')
        internal_depth = max(len(depth_segments) - 1, 0)
        # All descendants under the same immediate child directory are aggregated together.
        key = child_dir
        agg = aggregates.get(key)
        if not agg:
            agg = {
                "name": child_dir,
                "file_count": 0,
                "total_size": 0,
                "dir_set": {child_dir},
                "max_depth": 0,
            }
            aggregates[key] = agg
        agg["file_count"] += 1
        agg["total_size"] += file_size
        agg["dir_set"].add(relative_tail)
        if internal_depth > agg["max_depth"]:
            agg["max_depth"] = internal_depth

    parent_total = total_size_bytes
    rows = []
    for agg in aggregates.values():
        file_count = agg["file_count"]
        total_size = agg["total_size"]
        # Build drill-down URL using user-visible path conventions.
        child_db_dir = f"{db_dir_norm}{agg['name']}" if db_dir_norm else agg['name']
        child_user_path = utils.FileServerUtils.user_path_from_db_data(
            file_server_directories=child_db_dir,
            user_archives_location=user_archives_location,
            user_location_networked=False
        )
        name_display = f"<a href=\"{flask.url_for('archiver.dir_contents_summary', path=child_user_path)}\">{agg['name']}</a>"
        folder_count = max(len(agg["dir_set"]) - 1, 0)

        percent_of_parent = 0.0 if parent_total == 0 else round((total_size / parent_total) * 100, 1)

        rows.append({
            "Name": name_display,
            "# Files": file_count,
            "# Folders": folder_count,
            "Depth": agg.get("max_depth", 0),
            "Size": _format_bytes(total_size),
            "% of Current": f"{percent_of_parent:.1f}%",
            "_size_bytes": total_size,
        })

    summary_df = pd.DataFrame(rows)
    if not summary_df.empty:
        summary_df.sort_values(by="_size_bytes", ascending=False, inplace=True)
        summary_df.drop(columns=["_size_bytes"], inplace=True)

    current_files_df = pd.DataFrame(current_path_file_rows)
    if not current_files_df.empty:
        current_files_df.sort_values(by="_size_bytes", ascending=False, inplace=True)
        current_files_df.drop(columns=["_size_bytes"], inplace=True)
        current_files_df.sort_values(by="Filename", inplace=True)

    all_recursive_files_df = pd.DataFrame(all_recursive_file_rows)
    if not all_recursive_files_df.empty:
        all_recursive_files_df.sort_values(by="Size Bytes", ascending=False, inplace=True)
        all_recursive_files_df.sort_values(by="Filename", inplace=True)

    current_path_size_bytes = sum(row["_size_bytes"] for row in current_path_file_rows)

    summary_stats = {
        "Total Files (Current Path + Subfolders)": f"{total_files:,}",
        "Total Size (Current Path + Subfolders)": _format_bytes(total_size_bytes),
        "Total Size (GB)": f"{round(total_size_bytes / (1024 ** 3), 3):,.3f}",
        "Child Directories": f"{len(aggregates):,}",
        "Subfolders (All Levels)": f"{len(unique_descendant_dirs):,}",
        "Files in Current Path": f"{len(current_path_file_rows):,}",
        "Size in Current Directory": _format_bytes(current_path_size_bytes),
    }

    user_root_norm = _normalize_user_path_for_compare(user_archives_location)
    user_path_norm = _normalize_user_path_for_compare(user_path)
    parent_path = None
    if user_path_norm and user_path_norm != user_root_norm:
        # Parent path is computed in user-path space to preserve user expectations.
        parent_path_candidate = str(PureWindowsPath(user_path).parent)
        parent_path_candidate_norm = _normalize_user_path_for_compare(parent_path_candidate)
        if parent_path_candidate_norm and parent_path_candidate_norm != user_path_norm:
            parent_path = parent_path_candidate

    context = {
        "user_path": user_path,
        "parent_path": parent_path,
        "summary_stats": summary_stats,
    }
    return summary_df, current_files_df, all_recursive_files_df, context


@archiver.route("/api/server_change", methods=['GET', 'POST'])
@archiver.route("/server_change", methods=['GET', 'POST'])
def server_change():
    """
    Handles server change requests for the file server, either through a web form submission or an API request.

    This endpoint allows users with the appropriate permissions ('ADMIN' or 'ARCHIVIST') to perform server-side file operations such as deleting, renaming, moving, or creating directories and files.

    Access Methods:
    1. **Web Interface**:
       - Users can access a form to submit server change requests directly via the web interface.
    2. **API Requests**:
       - Users can make API requests by sending parameters in the URL query string, request headers, or form data.

    Supported HTTP Methods:
    - **GET**: Displays the server change form to the user.
    - **POST**: Processes the server change request, either from the submitted form or directly through an API request.

    Authentication:
    - **Web Interface**:
      - Users must be logged in and have the necessary permissions.
    - **API Requests**:
      - Users must provide valid credentials.
      - Parameters `user` and `password` must be provided in the URL parameters, request headers, or form data.

    Permissions:
    - Only users with roles `'ADMIN'` or `'ARCHIVIST'` can perform server changes.
    - Users with `'ADMIN'` role are exempt from limits on the number of files and data size affected by operations.

    Parameters (for API requests and form submissions):
    - `user` (str): The email of the user making the request. Provide in URL parameters, request headers, or form data.
    - `password` (str): The password of the user making the request. Provide in URL parameters, request headers, or form data.
    - `edit_type` (str): Specifies the type of server edit to perform. Must be one of:
        - `'DELETE'`: Deletes the item at `old_path`.
        - `'RENAME'`: Renames an item from `old_path` to `new_path`.
        - `'MOVE'`: Moves an item from `old_path` to `new_path`.
        - `'CREATE'`: Creates a new directory at `new_path`.
      Provide in URL parameters, request headers, or form data.
    - `old_path` (str): The original path for file/directory operations (required for `'DELETE'`, `'RENAME'`, `'MOVE'`). Provide in URL parameters, request headers, or form data.
    - `new_path` (str): The new path for file/directory operations (required for `'RENAME'`, `'MOVE'`, `'CREATE'`). Provide in URL parameters, request headers, or form data.

    Returns:
    - **Web Interface**:
      - On **GET**: Renders the server change form.
      - On successful **POST**: Redirects to the home page with a success message.
      - On error: Redirects to the home page with an error message.
    - **API Requests**:
      - On success: Returns a response with status code `200` and a success message.
      - On error: Returns a response with an appropriate status code and error message.

    Notes:
    - When using the web form, users should only fill in the fields relevant to the operation they wish to perform. The form validation ensures that only one operation is specified per request.
    - For API requests, all parameters (`user`, `password`, `edit_type`, `old_path`, `new_path`) can be supplied via URL parameters, request headers, or form data.
    - Limits on the number of files and total data size affected by operations are configurable in the application settings. Users with `'ADMIN'` role are exempt from these limits.
    - The endpoint uses the `ServerEdit` class to execute the requested file operations.
    - In case of an exception during the server change operation, an appropriate error message is returned, and the error is logged.

    Examples:
    - **Deleting a file via API**:
      - Parameters:
        - `edit_type=DELETE`
        - `old_path=/path/to/file.txt`
      - Provide authentication credentials (`user` and `password`).
    - **Renaming a directory via Web Form**:
      - Fill in `Current Path` with the current directory path.
      - Fill in `New Path` with the desired directory name or path.
      - Select `RENAME` as the edit type.

    Raises:
    - **Unauthorized (401)**: If the user is not authenticated or lacks the necessary permissions.
    - **Bad Request (400)**: If the form validation fails or required parameters are missing.
    - **Not Found (404)**: The source path for an API server change does not exist.
    - **Exception**: Various exceptions may be raised due to issues like invalid paths, access violations, or server errors.
    """
    
    # imported here to avoid circular import
    from archives_application.archiver.server_edit import ServerEdit, ServerEditPathNotFoundError

    def validate_single_change(form):
        """
        Checks if too many changes are requested in the form.
        
        Only one of the following pairs of form fields should have data:
        - path_delete
        - (current_path and new_path)
        - (asset_path and destination_path)
        - new_directory
        
        Returns:
        - True if more than one pair has data.
        - False otherwise.
        """
        changes_count = 0

        if form.path_delete.data:
            changes_count += 1

        if form.current_path.data and form.new_path.data:
            changes_count += 1

        if form.asset_path.data and form.destination_path.data:
            changes_count += 1

        if form.new_directory.data:
            changes_count += 1

        return changes_count > 1

    roles_allowed = ['ADMIN', 'ARCHIVIST']
    has_correct_permissions = lambda user: any([role in user.roles.split(",") for role in roles_allowed])
    new_path = None
    old_path = None
    edit_type = None
    user_email = None
    user = None
    user_is_admin = False

    # Check if the request includes user credentials or is from a logged in user. 
    request_is_authenticated = False
    form_request = True
    user_param = utils.FlaskAppUtils.retrieve_request_param('user', None)
    if user_param:
        form_request = False
        password_param = utils.FlaskAppUtils.retrieve_request_param('password')
        user = UserModel.query.filter_by(email=user_param).first()

        # If there is a matching user to the request parameter, the password matches and that account has admin role...
        if user and bcrypt.check_password_hash(user.password, password_param) and has_correct_permissions(user=user):
            request_is_authenticated = True
            user_email = user.email
            user_is_admin = utils.FlaskAppUtils.has_admin_role(user)
            new_path = utils.FlaskAppUtils.retrieve_request_param('new_path')
            old_path = utils.FlaskAppUtils.retrieve_request_param('old_path')
            edit_type = utils.FlaskAppUtils.retrieve_request_param('edit_type')
            

    elif current_user:
        if current_user.is_authenticated and has_correct_permissions(current_user):
            request_is_authenticated = True
            user_is_admin = utils.FlaskAppUtils.has_admin_role(current_user)

    if not request_is_authenticated:
        return flask.Response("Unauthorized", status=401)
    
    # retrieve limits to how much can be changed on the server, but if the user has admin credentials,
    # there are no limits and they are set to zero
    files_limit = flask.current_app.config.get('SERVER_CHANGE_FILES_LIMIT')
    data_limit = flask.current_app.config.get('SERVER_CHANGE_DATA_LIMIT')
    archives_location = flask.current_app.config.get('ARCHIVES_LOCATION')
    
    # if either the user or current user has admin credentials, there are no limits
    if user_is_admin:
        files_limit, data_limit = 0, 0

    # if this is a user using the form to elicit a server change, we will validate the form
    # and retrieve ServerEdit object params
    if form_request:
        form = archiver_forms.ServerChangeForm()
        if form.validate_on_submit():
            # raise error if multiple edits are submitted on single form
            if validate_single_change(form):
                flask.flash("Too many changes requested. Please submit a single change at a time.", 'error')
                return flask.redirect(flask.url_for('archiver.server_change'))

            user_email = current_user.email

            # If the user entered a path to delete
            if form.path_delete.data:
                old_path = form.path_delete.data
                edit_type = 'DELETE'

            # If the user entered a path to change and the desired path change
            if form.current_path.data and form.new_path.data:
                old_path = form.current_path.data
                new_path = form.new_path.data
                edit_type = 'RENAME'

            # If the user entered a path to an asset to move and a location to move it to
            if form.asset_path.data and form.destination_path.data:
                old_path = form.asset_path.data
                new_path = form.destination_path.data
                edit_type = 'MOVE'

            # If user entered a path for a new directory to be made
            if form.new_directory.data:
                new_path = form.new_directory.data
                edit_type = 'CREATE'
    
    # if we have ServerEdit object params, we will execute the change
    if edit_type:
        try:   
            server_edit = ServerEdit(server_location=archives_location,
                                     change_type=edit_type,
                                     new_path=new_path,
                                     old_path=old_path,
                                     exclusion_functions=[exclude_filenames, exclude_extensions])
            nq_results = server_edit.execute(files_limit=files_limit, effected_data_limit=data_limit)


            # record the change in the database
            editor = UserModel.query.filter_by(email=user_email).first()
            change_model = ServerChangeModel(old_path=server_edit.old_path,
                                             new_path=server_edit.new_path,
                                             change_type=server_edit.change_type,
                                             files_effected=server_edit.files_effected,
                                             data_effected=server_edit.data_effected,
                                             date=datetime.now(),
                                             user_id=editor.id)
            db.session.add(change_model)
            db.session.commit()

            # retrieve change_model id and add it to the nq_results
            nq_results['server change index'] = change_model.id

            # if this is a form request, we will flash a message and redirect to the server change form
            if form_request:
                flask.flash(f"Requested '{edit_type}' change executed and recorded.", 'success')
                return flask.redirect(flask.url_for('archiver.server_change'))
            
            # if this is an API request, we will return 200 and enqueing results
            nq_results = utils.serializable_dict(nq_results)
            return flask.Response(json.dumps(nq_results), status=200)

        except ServerEditPathNotFoundError as e:
            if form_request:
                return utils.FlaskAppUtils.web_exception_subroutine(
                    flash_message="Error processing or executing change: ",
                    thrown_exception=e,
                    app_obj=flask.current_app,
                )
            flask.current_app.logger.warning("Server change source path does not exist: %s", e.entered_path)
            return flask.jsonify({"error": "Source path does not exist", "path": e.entered_path}), 404

        except Exception as e:
            m = "Error processing or executing change: "
            if form_request:
                return utils.FlaskAppUtils.web_exception_subroutine(
                    flash_message=m,
                    thrown_exception=e,
                    app_obj=flask.current_app
                    )
            
            # for AttributeError("'NoneType' object has no attribute 'replace'")
            if str(e) == "'NoneType' object has no attribute 'replace'":
                m = "No old_path parameter provided: "

            return utils.FlaskAppUtils.api_exception_subroutine(response_message=m, thrown_exception=e)
    
    return flask.render_template('server_change.html', title='Make change to file server', form=form)


@archiver.route("/batch_move", methods=['GET', 'POST'])
def batch_move_edit():
    """
    Handles batch moving of selected files or directories from a source directory to a destination directory.

    This endpoint provides a form that allows users to select multiple files or subdirectories within a specified source directory (`asset_path`) and move them collectively to a destination directory (`destination_path`).
    Request parameters can be sent in either th url or request headers.

    Workflow:
    1. The user enters the `asset_path`, which is the path to the source directory containing items to move.
    2. The endpoint displays the contents of the specified source directory.
    3. The user selects one or more files or subdirectories (`contents_to_move`) from the displayed contents.
    4. The user specifies the `destination_path` where the selected items will be moved.
    5. Upon form submission, the selected items are moved to the destination directory.

    Supported Methods:
    - **GET**: Renders the batch move form for user input.
    - **POST**: Processes the submitted form and initiates the batch move operation.

    Form Fields:
    - `asset_path` (str): The path to the source directory containing the items to move.
    - `contents_to_move` (List[str]): A list of filenames or subdirectory names selected for moving.
    - `destination_path` (str): The path to the destination directory where items will be moved.

    Returns:
    - **HTML Template**: Renders the batch move form along with success or error messages based on the operation's outcome.

    Notes:
    - Users must be authenticated and have the necessary permissions to perform batch move operations.
    - There may be limits on the number of files and the total data size that can be moved unless the user has administrative privileges.
    - If the user has admin permissions and includes the query parameter `test=true`, the batch move task will execute synchronously for testing purposes.
    - Error messages will be displayed if the operation encounters issues, such as invalid paths or permission errors.

    Examples:
    - Use this endpoint to move multiple project folders from a staging directory to an archive location in a single operation.
    - Organize files by moving selected documents from one directory to another without moving all contents.

    Raises:
    - **Unauthorized**: If the user is not authenticated or lacks the required permissions.
    - **Exception**: Various exceptions may be raised due to issues like invalid paths, access violations, or server errors.
    """
    
    # imported here to avoid circular import
    from archives_application.archiver.server_edit import directory_contents_quantities
    from archives_application.archiver.archiver_tasks import batch_move_edits_task

    # determine if the request is for testing the associated worker task
    # if the testing worker task, the task will be executed on this process and
    # not enqueued to be executed by the worker
    testing = is_test_request()

    # retrieve limits to how much can be changed on the server, but if the user has admin credentials,
    # there are no limits and they are set to zero
    files_limit = flask.current_app.config.get('SERVER_CHANGE_FILES_LIMIT')
    data_limit = flask.current_app.config.get('SERVER_CHANGE_DATA_LIMIT')
    archives_location = flask.current_app.config.get('ARCHIVES_LOCATION')
    choose_contents = False

    form = archiver_forms.BatchMoveEditForm()
    contents_choices = []
    if form.asset_path.data:
        app_asset_path = utils.FlaskAppUtils.user_path_to_app_path(path_from_user=form.asset_path.data,
                                                                   app=flask.current_app)
        contents_dir_size_tuple = lambda dir: directory_contents_quantities(dir_path=os.path.join(app_asset_path, dir),
                                                                            server_location=archives_location,
                                                                            db=db)
        # Set the choices for contents_to_move based on the asset_path
        user_asset_path = form.asset_path.data
        app_asset_path = utils.FlaskAppUtils.user_path_to_app_path(path_from_user=user_asset_path, app=flask.current_app)
        contents = os.listdir(app_asset_path)
        
        if not contents:
            flask.flash(f"No contents found in {user_asset_path}", 'error')
            return flask.redirect(flask.url_for('archiver.batch_move_edit'))
        contents_dirs = [c for c in contents if os.path.isdir(os.path.join(app_asset_path, c))]
        contents_files = [c for c in contents if os.path.isfile(os.path.join(app_asset_path, c))]
        # if the user has selected contents to move, do not bother with contents sizes
        if form.contents_to_move.data and form.contents_to_move.data != []:
            contents_choices = [(c, f"{c} (dir)") for c in contents_dirs]
            contents_choices += [(c, f"{c} (file)") for c in contents_files]

        # otherwise provide the contents sizes
        else:
            contents_choices = []
            size_as_mb = lambda size: round(size / 1024 / 1024, 2)
            # add directories to the contents_dict
            for c_dir in contents_dirs:
                c_dir_file_count, c_dir_size = contents_dir_size_tuple(c_dir)
                c_dir_size = size_as_mb(c_dir_size)
                contents_choices.append((c_dir, f"{c_dir} (dir, {c_dir_file_count} files, {c_dir_size} MBs)"))
            
            # add files to the contents_dict
            for content_file in contents_files:
                file_size_mb = size_as_mb(os.path.getsize(os.path.join(app_asset_path, content_file)))
                contents_choices.append((content_file, f"{content_file} (file, {file_size_mb} MBs)"))
        
        form.contents_to_move.choices = contents_choices

    if form.validate_on_submit():
        try:
            # if the user has admin credentials, there are no limits
            if utils.FlaskAppUtils.has_admin_role(current_user):
                files_limit, data_limit = 0, 0

            # if useer entered an asset path, we will convert it to an app path
            # and re-render the page with the contents of the directory as checkboxes
            user_asset_path = form.asset_path.data
            user_destination_path = form.destination_path.data
            if form.asset_path.data:
                
                # if the user has not selected contents to move, we will render the page with the checkboxes
                # so that the user can select the contents to move.
                if not form.contents_to_move.data:

                    # get the contents of the directory and render the page with the checkboxes
                    # distinguis between directories and files in case a directory and file have the same name
                    choose_contents = True

                    choices_form = archiver_forms.BatchMoveEditForm()
                    choices_form.contents_to_move.choices = contents_choices
                    choices_form.asset_path.data = user_asset_path
                    return flask.render_template('batch_move.html', title='Batch Move', form=choices_form, choose_contents=choose_contents)

                # if the user has selected contents to move, we will enqueue the task to move the contents
                if form.contents_to_move.data and form.contents_to_move.data != []:
                    contents_to_move = form.contents_to_move.data
                    batch_move_params = {"user_target_path": user_asset_path,
                                         "user_destination_path": user_destination_path,
                                         "user_id": current_user.id,
                                         "user_contents_to_move": contents_to_move}
                    
                    # if test call, execute the batch task on this process and return the results.
                    # Allows for simpler debugging of the task function.
                    if testing:
                        test_job_id = f"{batch_move_edits_task.__name__}_test_{datetime.now().strftime(r'%Y%m%d%H%M%S')}"
                        new_task_record = WorkerTaskModel(task_id=test_job_id,
                                                        time_enqueued=str(datetime.now()),
                                                        origin='test',
                                                        function_name=batch_move_edits_task.__name__,
                                                        status= "queued")
                        db.session.add(new_task_record)
                        db.session.commit()
                        batch_move_params['queue_id'] = test_job_id
                        batch_move_results = batch_move_edits_task(**batch_move_params)
                        batch_move_results = utils.serializable_dict(batch_move_results)
                        return flask.jsonify(batch_move_results)
                    

                    # get total size of files and number of files to be moved to check against limits
                    if files_limit or data_limit:
                        files_num_effected, data_effected = 0, 0
                        for to_move_item in contents_to_move:
                            to_move_item_path = os.path.join(app_asset_path, to_move_item)
                            if os.path.isdir(to_move_item_path):
                                to_move_item_size, to_move_item_file_count = contents_dir_size_tuple(to_move_item)
                                files_num_effected += to_move_item_file_count
                                data_effected += to_move_item_size
                            
                            else:
                                files_num_effected += 1
                                data_effected += os.path.getsize(to_move_item_path)
                    
                        if files_num_effected > files_limit or data_effected > data_limit:
                            e_mssg = f"""
                            The content of the change requested surpasses the limits set.
                            Try splitting the change into smaller parts:
                            {user_asset_path}
                            Files effected: {files_num_effected}
                            Data effected: {data_effected}
                            """
                            raise Exception(e_mssg)

                    # create batch_move info json dictionary
                    batch_move_info = {"parameters": batch_move_params,
                                    "files_limit": files_limit,
                                    "data_limit": data_limit}
                    # enqueue the task to be executed by the worker
                    nq_results = utils.RQTaskUtils.enqueue_new_task(db=db,
                                                                    enqueued_function=batch_move_edits_task,
                                                                    task_kwargs=batch_move_params,
                                                                    task_info=batch_move_info,
                                                                    timeout=None)
                    
                    success_message = f"Batch move task enqueued (job id: {nq_results['_id']})\nIt may take some time for the batch operation to complete."
                    flask.flash(success_message, 'success')
                    return flask.redirect(flask.url_for('archiver.batch_move_edit'))
        
        except Exception as e:
            m = "Error processing or executing batch move"
            return utils.FlaskAppUtils.web_exception_subroutine(
                flash_message=m,
                thrown_exception=e,
                app_obj=flask.current_app
            )

    return flask.render_template('batch_move.html', title='Batch Move', form=form, choose_contents=choose_contents)


@archiver.route("/api/consolidate_dirs", methods=['GET', 'POST'])
@archiver.route("/consolidate_dirs", methods=['GET', 'POST'])
def consolidate_dirs():
    """
    Consolidates directories by moving contents from a source directory to a destination directory.
    This endpoint allows users to merge the contents of one directory into another, optionally removing the source directory afterwards.
    Request parameters can be sent either via the web form or included in the request.

    Access Methods:
    - **Web Interface**:
      - Users can access a form to submit consolidation requests directly via the web interface.
    - **API Requests**:
      - Users can make API requests by sending parameters in the URL query string, request headers, or form data.

    Supported Methods:
    - **GET**: Displays the consolidation form to the user.
    - **POST**: Processes the consolidation request, either from the submitted form or directly through an API request.

    Authentication:
    - **Web Interface**:
      - Users must be logged in and have the necessary permissions.
    - **API Requests**:
      - Users must provide valid credentials.
      - Parameters `user` and `password` must be provided in the URL parameters, request headers, or form data.

    Permissions:
    - Only users with roles `'ADMIN'` or `'ARCHIVIST'` can perform consolidation.
    - Users with `'ADMIN'` role are exempt from limits on the number of files and data size affected by operations.

    Parameters (for API requests and form submissions):
    - `user` (str): The email of the user making the request. Provide in URL parameters, request headers, or form data.
    - `password` (str): The password of the user making the request. Provide in URL parameters, request headers, or form data.
    - `asset_path` (str): The path to the source directory containing the contents to be moved.
    - `destination_path` (str): The path to the destination directory where the contents will be moved.
    - `remove_source` (bool, optional): Whether to remove the source directory after consolidation. Defaults to `True`.

    Returns:
    - **Web Interface**:
      - On **GET**: Renders the consolidation form.
      - On successful **POST**: Redirects to the home page with a success message.
      - On error: Redirects to the home page with an error message.
    - **API Requests**:
      - On success: Returns a response with status code `200` and a success message.
      - On error: Returns a response with an appropriate status code and error message.

    Notes:
    - When using the web form, users should fill in the fields `asset_path`, `destination_path`, and optionally the removal checkbox.
    - For API requests, all parameters (`user`, `password`, `asset_path`, `destination_path`, `remove_source`) can be supplied via URL parameters, request headers, or form data. Boolean values must be `true` or `false` (case-insensitive).
    - Limits on the number of files and total data size affected by operations are configurable in the application settings. Users with `'ADMIN'` role are exempt from these limits.
    - If the user has admin permissions and includes the query parameter `test=true`, the consolidation task will execute synchronously for testing purposes.
    - The endpoint uses the `consolidate_dirs_edit_task` function to perform the consolidation operation.
    - Error messages will be displayed if the operation encounters issues, such as invalid paths or permission errors.

    Examples:
    - **Consolidating directories via API**:
      - Parameters:
        - `asset_path=/path/to/source_directory`
        - `destination_path=/path/to/destination_directory`
        - `remove_source=true`
      - Provide authentication credentials (`user` and `password`).
    - **Consolidating directories via Web Form**:
      - Fill in `Path to Target Directory` with the source directory path.
      - Fill in `Destination Directory Path` with the destination directory path.
      - Optionally check `Remove Empty Directories` to delete the source directory after consolidation.

    Raises:
    - **Unauthorized (401)**: If the user is not authenticated or lacks the necessary permissions.
    - **Bad Request (400)**: If the form validation fails or required parameters are missing.
    - **Exception**: Various exceptions may be raised due to issues like invalid paths, access violations, or server errors.
    """
    # imported here to avoid circular import
    from archives_application.archiver.server_edit import directory_contents_quantities
    from archives_application.archiver.archiver_tasks import consolidate_dirs_edit_task
    form = archiver_forms.BatchServerEditForm()
    testing = False
    
    roles_allowed = ['ADMIN', 'ARCHIVIST']
    has_correct_permissions = lambda user: any([role in user.roles.split(",") for role in roles_allowed]) 
    request_is_authenticated = False
    form_request = True
    # Check if the request includes user credentials or is from a logged in user.
    user_param = utils.FlaskAppUtils.retrieve_request_param('user', None)
    if user_param:
        form_request = False
        password_param = utils.FlaskAppUtils.retrieve_request_param('password')
        user = UserModel.query.filter_by(email=user_param).first()

        # If there is a matching user to the request parameter, the password matches and that account has admin role...
        if user and bcrypt.check_password_hash(user.password, password_param) and has_correct_permissions(user=user):
            request_is_authenticated = True
            user_email = user.email

    elif current_user:
        if current_user.is_authenticated and has_correct_permissions(current_user):
            user = current_user
            request_is_authenticated = True

    if not request_is_authenticated:
        return flask.Response("Unauthorized", status=401)

    # determine if the request is for testing the associated worker task
    # if the testing worker task, the task will be executed on this process and
    # not enqueued to be executed by the worker
    testing = is_test_request()
    
    # retrieve limits to how much can be changed on the server, but if the user has admin credentials,
    # there are no limits and they are set to zero
    files_limit = flask.current_app.config.get('SERVER_CHANGE_FILES_LIMIT')
    data_limit = flask.current_app.config.get('SERVER_CHANGE_DATA_LIMIT')
    archives_location = flask.current_app.config.get('ARCHIVES_LOCATION')
    
    # if the request includes an asset_path or the form is submitted, we will process the consolidation
    processing_consolidation = bool(user_param) or form.validate_on_submit()
    if processing_consolidation:
        try:
            
            # if the user has admin credentials, there are no limits
            if utils.FlaskAppUtils.has_admin_role(user):
                files_limit, data_limit = 0, 0
            
            remove_asset = True
            if form_request:
                user_asset_path = form.asset_path.data
                user_destination_path = form.destination_path.data
                remove_asset = form.remove_asset.data
            
            else:
                user_asset_path = utils.FlaskAppUtils.retrieve_request_param('asset_path', None)
                user_destination_path = utils.FlaskAppUtils.retrieve_request_param('destination_path', None)
                if utils.FlaskAppUtils.retrieve_request_param(
                    'remove_empty_dirs', None
                ) is not None:
                    raise utils.RequestParameterValidationError(
                        'remove_empty_dirs has been renamed to remove_source.'
                    )
                remove_asset = utils.FlaskAppUtils.retrieve_request_param(
                    'remove_source', default_value=True, param_is_bool=True
                )
            
            # if the user has not provided an asset path or destination path, raise an exception
            if not user_asset_path or not user_destination_path:
                if not user_asset_path:
                    raise Exception("No asset path provided.")
                if not user_destination_path:
                    raise Exception("No destination path provided.")

            app_asset_path = utils.FlaskAppUtils.user_path_to_app_path(path_from_user=user_asset_path,
                                                                       app=flask.current_app)
            files_num_effected, data_effected = directory_contents_quantities(dir_path=app_asset_path,
                                                                              server_location=archives_location,
                                                                              db = db)
            if files_limit or data_limit:
                if files_num_effected > files_limit or data_effected > data_limit:
                    e_mssg = f"""
                    The content of the change requested surpasses the limits set.
                    Try splitting the change into smaller parts:
                    {user_asset_path}
                    Files effected: {files_num_effected}
                    Data effected: {data_effected}
                    """
                    raise Exception(e_mssg)
            
            consolidation_params = {"user_target_path": user_asset_path,
                                    "user_destination_path": user_destination_path,
                                    "user_id": user.id,
                                    "remove_target": remove_asset,
                                    "removal_timeout": 1200}
            
            # if test call, execute the batch task on this process and return the results.
            # Allows for simpler debugging of the task function.
            if testing:
                test_job_id = f"{consolidate_dirs_edit_task.__name__}_test_{datetime.now().strftime(r'%Y%m%d%H%M%S')}"
                new_task_record = WorkerTaskModel(task_id=test_job_id,
                                                  time_enqueued=str(datetime.now()),
                                                  origin='test',
                                                  function_name=consolidate_dirs_edit_task.__name__,
                                                  status= "queued")
                db.session.add(new_task_record)
                db.session.commit()
                consolidation_params['queue_id'] = test_job_id
                consolidation_results = consolidate_dirs_edit_task(**consolidation_params)
                consolidation_results = utils.serializable_dict(consolidation_results)
                return flask.jsonify(consolidation_results)
            
            # create batch_move info json dictionary
            dirs_consolidation_info = {"parameters": consolidation_params,
                                       "files_limit": files_limit,
                                       "data_limit": data_limit,
                                       "data_effected": data_effected,
                                       "files_effected": files_num_effected}
            
            # enqueue the task to be executed by the worker
            nq_results = utils.RQTaskUtils.enqueue_new_task(db=db,
                                                            enqueued_function=consolidate_dirs_edit_task,
                                                            task_kwargs=consolidation_params,
                                                            task_info=dirs_consolidation_info,
                                                            timeout=None)
            
            success_message = f"Batch move task enqueued (job id: {nq_results['_id']})\nIt may take some time for the batch operation to complete."
            
            if form_request:
                flask.flash(success_message, 'success')
                return flask.redirect(flask.url_for('archiver.consolidate_dirs'))
            else:
                # if this was an API request, we will return the results as a json response
                nq_results['consolidation info'] = dirs_consolidation_info
                nq_results = utils.serializable_dict(nq_results)
                return flask.Response(json.dumps(nq_results), status=200)

        except utils.RequestParameterValidationError as e:
            if form_request:
                return utils.FlaskAppUtils.web_exception_subroutine(
                    flash_message="Invalid consolidation request",
                    thrown_exception=e,
                    app_obj=flask.current_app
                )

            return flask.Response(str(e), status=400)

        except Exception as e:
            m = "Error processing or executing batch change"
            
            if form_request:
                return utils.FlaskAppUtils.web_exception_subroutine(
                    flash_message=m,
                    thrown_exception=e,
                    app_obj=flask.current_app
                )
            
            else:
                return utils.FlaskAppUtils.api_exception_subroutine(response_message=m, thrown_exception=e)

    return flask.render_template('consolidate_edit.html', title='Consolidate Directories', form=form)
            

@archiver.route("/upload_file", methods=['GET', 'POST'])
@login_required
def upload_file():
    """
    Handles the upload of a single file to the archive by authenticated users.
    This endpoint allows users to upload a file to the server and archive it in a specified directory. Users must be logged in to access this functionality.

    Workflow:
    1. The user navigates to the upload page and is presented with a form to upload a file.
    2. The user selects a file and fills in required metadata such as the destination directory and project number.
    3. Upon form submission, the file is saved to a temporary location and then moved to the archive destination.
    4. The file's metadata is recorded in the database.
    5. The user is redirected to the home page with a success message.

    Supported Methods:
    - **GET**: Renders the upload file form for the user.
    - **POST**: Processes the uploaded file and form data.

    Form Fields:
    - `project_number` (str, optional): The project number associated with the file.
    - `destination_directory` (str, optional): The filing code directory where the file will be archived.
    - `destination_path` (str, optional): The full path to the destination directory. If provided, the filing code and project number are ignored.
    - `document_date` (Date, optional): The date of the document associated with the file.
    - `new_filename` (str, optional): The new filename for the file. If not provided, the original filename is used.
    - `upload` (File): The file to upload. Required.
    - `notes` (str, optional): Any additional notes or comments about the file.

    Returns:
    - **HTML Template**: Renders the upload form on GET requests.
    - On successful **POST**: Redirects to the home page with a success message.
    - On error: Renders the form again with error messages.

    Notes:
    - Users must be authenticated to access this endpoint.
    - The maximum allowed file size is defined in the application configuration.
    - Only certain file types may be allowed, as defined by the application's settings.
    - The `destination_directory` must be one of the predefined choices in the application configuration.

    Raises:
    - **Unauthorized**: If the user is not authenticated.
    - **ValidationError**: If the form data is invalid or missing required fields.
    - **Exception**: Various exceptions may be raised due to issues like file save errors or database errors.
    """
    # import task function here to avoid circular import
    from archives_application.archiver.archiver_tasks import add_file_to_db_task

    form = archiver_forms.UploadFileForm()
    # set filing code choices from app config
    form.destination_directory.choices = sorted(flask.current_app.config.get('DIRECTORY_CHOICES'))
    if form.validate_on_submit():
        try:
            archival_filename = form.upload.data.filename
            temp_path = utils.FlaskAppUtils.create_temp_filepath(archival_filename)
            form.upload.data.save(temp_path)

            # raise exception if there is not the required fields filled out in the submitted form.
            if not ((form.project_number.data and form.destination_directory.data) or form.destination_path.data):
                raise Exception(
                    "Missing required fields -- either project_number and Destination_directory or destination_path")

            if form.new_filename.data:
                archival_filename = utils.FilesUtils.cleanse_filename(form.new_filename.data)

            # cleanse the project number value
            project_num = form.project_number.data
            if project_num:
                project_num = utils.sanitize_unicode(project_num.strip())
            
            arch_file = ArchivalFile(current_path=temp_path,
                                     project=project_num,
                                     new_filename=archival_filename,
                                     notes=form.notes.data,
                                     destination_dir=form.destination_directory.data,
                                     directory_choices=flask.current_app.config.get('DIRECTORY_CHOICES'),
                                     archives_location=flask.current_app.config.get('ARCHIVES_LOCATION'))
            
            destination_filename = arch_file.assemble_destination_filename()
            # If a user enters a path to destination directory instead of File code and project number...
            if form.destination_path.data:
                app_destination_path = utils.FlaskAppUtils.user_path_to_app_path(path_from_user=form.destination_path.data,
                                                                                 app=flask.current_app)
                arch_file.cached_destination_path = os.path.join(app_destination_path, arch_file.new_filename)
                destination_filename = archival_filename
                
            
            upload_size = os.path.getsize(temp_path)
            archiving_successful, archiving_exception = arch_file.archive_in_destination()

            # If the file was successfully moved to its destination, we will save the data to the database
            if archiving_successful:
                
                # if a location path was provided we do not record the filing code
                recorded_filing_code = arch_file.file_code if not form.destination_path.data else None
                recorded_destination_path = utils.FileServerUtils.archive_relative_path(
                    arch_file.get_destination_path(),
                    flask.current_app.config.get('ARCHIVES_LOCATION')
                )
                
                # add the archiving event to the database
                archived_file = ArchivedFileModel(destination_path=recorded_destination_path,
                                                  project_number=arch_file.project_number,
                                                  date_archived=datetime.now(),
                                                  document_date=form.document_date.data,
                                                  destination_directory=arch_file.destination_dir,
                                                  file_code=recorded_filing_code,
                                                  archivist_id=current_user.id,
                                                  file_size=upload_size,
                                                  notes=arch_file.notes,
                                                  filename=destination_filename)
                db.session.add(archived_file)
                db.session.commit()
                
                
                # enqueue the task of adding the file to the database
                add_file_kwargs = {'filepath': arch_file.get_destination_path(), 'archiving': False} #TODO add archiving functionality for if the file is being uploaded by archivist
                nq_results = utils.RQTaskUtils.enqueue_new_task(db=db,
                                                                enqueued_function=add_file_to_db_task,
                                                                task_kwargs=add_file_kwargs,
                                                                timeout=None)
                
                user_destination_path = utils.FileServerUtils.app_path_to_user_path(
                    arch_file.get_destination_path(),
                    flask.current_app.config.get('ARCHIVES_LOCATION'),
                    flask.current_app.config.get('USER_ARCHIVES_LOCATION')
                )
                flask.flash(f'File archived here: \n{user_destination_path}', 'success')
                return flask.redirect(flask.url_for('archiver.upload_file'))

            else:
                raise Exception(
                    f"Following error while trying to archive file, {form.new_filename.data}:\nException: {archiving_exception}")

        except Exception as e:
            m = "Error occurred while trying to read form data, move the asset, or record asset info in database: "
            return utils.FlaskAppUtils.web_exception_subroutine(
                flash_message=m,
                thrown_exception=e,
                app_obj=flask.current_app
            )

    return flask.render_template('upload_file.html', title='Upload File to Archive', form=form)


@archiver.route("/api/upload_file", methods=['POST'])
def upload_file_api():
    """Uploads a file to the server via API.

    This endpoint allows clients to upload a file to the server through a POST request. The file is processed,
    archived to the appropriate location based on the provided parameters, and metadata is stored in the database.

    Args:
        None

    Form Data:
        file (FileStorage): The file object to be uploaded.
        project_number (str): The project number associated with the file.
        destination_directory (str): The destination directory code where the file will be archived.
        destination_path (str, optional): The full path to the destination directory. If provided, overrides project_number and destination_directory.
        notes (str, optional): Any notes to be stored with the file metadata.
        document_date (str, optional): The date associated with the document (format: 'YYYY-MM-DD').

    Headers:
        Content-Type (str): Must be 'multipart/form-data' to handle file uploads.

    Returns:
        Response: A JSON response indicating the status of the upload operation.

        Success (HTTP 200):
        {
            "message": "File uploaded successfully.",
            "file_id": (int) ID of the archived file in the database,
            "destination_path": (str) The path where the file was stored.
        }

        Failure (HTTP 400 or 500):
        {
            "error": "Description of the error that occurred."
        }

    Raises:
        400 Bad Request: If required form data is missing or invalid.
        500 Internal Server Error: If an unexpected error occurs during file processing or archiving.

    Usage:
        - Clients should send a POST request to this endpoint with the file and required metadata.
        - The file will be archived in the appropriate directory based on the project number and destination code.
        - Metadata about the file will be stored in the database for future reference.

    Example:
        Request:
            POST /api/upload_file
            Headers:
                Content-Type: multipart/form-data
            Form Data:
                - file: (File) The file to upload.
                - project_number: "PRJ-2021-001"
                - destination_directory: "E5 - Correspondence"
                - notes: "Quarterly meeting notes."
                - document_date: "2021-07-15"

        Response (Success):
            {
                "message": "File uploaded successfully.",
                "file_id": 12345,
                "destination_path": "/archives/PRJ-2021-001/E5 - Correspondence/PRJ-2021-001.E5.meeting_notes.pdf"
            }

        Response (Failure):
            {
                "error": "Missing required parameter: project_number."
            }
    """

    # import task function here to avoid circular import
    from archives_application.archiver.archiver_tasks import add_file_to_db_task

    request_authenticated = False
    user_param = utils.FlaskAppUtils.retrieve_request_param('user', None)
    if user_param:
        password_param = utils.FlaskAppUtils.retrieve_request_param('password', None)
        user = UserModel.query.filter_by(email=user_param).first()

        if user and bcrypt.check_password_hash(user.password, password_param):
            request_authenticated = True
    
    if not request_authenticated:
        return flask.Response("Unauthorized", status=401)
    
    try:
        if 'file' not in flask.request.files:
            return flask.Response("No file in request", status=400)
        
        uploaded_file = flask.request.files['file']
        if uploaded_file.filename == '':
            return flask.Response("No file selected", status=400)

        # Get parameters from the request
        project_number = utils.FlaskAppUtils.retrieve_request_param('project_number')
        destination_directory = utils.FlaskAppUtils.retrieve_request_param('destination_directory')
        destination_path = utils.FlaskAppUtils.retrieve_request_param('destination_path')
        notes = utils.FlaskAppUtils.retrieve_request_param('notes')
        document_date = utils.FlaskAppUtils.retrieve_request_param('document_date')

        # Validate required parameters (same logic as upload_file)
        if not ((project_number and destination_directory) or destination_path):
            response_args = flask.request.args.copy()
            response_header_args = flask.request.headers.copy()
            
            # combine request and header args into single dict
            response_args.update(response_header_args)
             
            password_val = utils.FlaskAppUtils.retrieve_request_param('password')
            if password_val:
                response_args['password'] = ''.join(['*' for _ in range(len(password_val))])
            
            response_text = f"""
            Missing required fields -- either project_number and destination_directory or destination_path.
            Request args: {response_args}
            """
            return flask.Response(response_text, status=400)

        # Save file to temporary directory
        filename = utils.FilesUtils.cleanse_filename(uploaded_file.filename)
        temp_path = utils.FlaskAppUtils.create_temp_filepath(filename)
        uploaded_file.save(temp_path)
        upload_size = os.path.getsize(temp_path)

        # Create ArchivalFile object
        arch_file = ArchivalFile(
            current_path=temp_path,
            project=project_number,
            notes=notes,
            destination_dir=destination_directory,
            document_date=document_date,
            directory_choices=flask.current_app.config.get('DIRECTORY_CHOICES'),
            archives_location=flask.current_app.config.get('ARCHIVES_LOCATION')
        )

        # If destination_path is provided, use it instead
        if destination_path:
            app_destination_path = utils.FlaskAppUtils.user_path_to_app_path(
                path_from_user=destination_path,
                app=flask.current_app
            )
            
            # Verify destination_path is a directory
            if not os.path.isdir(app_destination_path):
                return flask.Response(f"Destination path is not a directory: {destination_path}", status=400)
                
            arch_file.cached_destination_path = os.path.join(app_destination_path, arch_file.assemble_destination_filename())
        
        # Archive the file
        archiving_successful, archiving_exception = arch_file.archive_in_destination()
        if archiving_successful:
            # Record the archiving event in the database            
            destination_filename = arch_file.assemble_destination_filename()
            
            # If a location path was provided we do not record the filing code
            recorded_filing_code = arch_file.file_code if not destination_path else None
            recorded_destination_path = utils.FileServerUtils.archive_relative_path(
                arch_file.get_destination_path(),
                flask.current_app.config.get('ARCHIVES_LOCATION')
            )
            
            # Add the archiving event to the database
            archived_file = ArchivedFileModel(
                destination_path=recorded_destination_path,
                project_number=arch_file.project_number,
                date_archived=datetime.now(),
                document_date=document_date,
                destination_directory=arch_file.destination_dir,
                file_code=recorded_filing_code,
                archivist_id=user.id,
                file_size=upload_size,
                notes=arch_file.notes,
                filename=destination_filename
            )
            db.session.add(archived_file)
            db.session.commit()
            
            # Enqueue the task of adding the file to the database
            add_file_kwargs = {'filepath': arch_file.get_destination_path(), 'archiving': True}
            nq_results = utils.RQTaskUtils.enqueue_new_task(
                db=db,
                enqueued_function=add_file_to_db_task,
                task_kwargs=add_file_kwargs,
                timeout=None
            )
            
            # Prepare response with success information
            response = {
                "message": "File uploaded successfully",
                "file_id": archived_file.id,
                "destination_path": arch_file.get_destination_path(),
                "task_id": nq_results.get('_id')
            }
            return flask.Response(json.dumps(utils.serializable_dict(response)), status=200)
        else:
            raise Exception(
                f"Following error while trying to archive file, {filename}:\nException: {archiving_exception}")
        
    except Exception as e:
        return utils.FlaskAppUtils.api_exception_subroutine(
            response_message="Error processing archiving request:",
            thrown_exception=e
        )


@archiver.route("/inbox_item", methods=['GET', 'POST'])
@utils.FlaskAppUtils.roles_required(['ADMIN', 'ARCHIVIST'])
def inbox_item():
    """Processes and archives files from the archivist's inbox.

    This endpoint allows archivists to process files placed in their inbox directory. It sequentially presents each file
    to the user, along with a preview, and collects metadata required for archiving. The user can provide information such as
    project number, destination directory, new filename, notes, and document date.

    Args:
        None

    Form Data:
        download_item (SubmitField): Button to download a copy of the current file.
        project_number (str): The project number associated with the file.
        destination_directory (str): The code of the destination directory where the file will be archived.
        destination_path (str, optional): Custom path to archive the file if not using standard directories.
        new_filename (str, optional): New name for the file if renaming is desired.
        notes (str, optional): Notes or comments about the file.
        document_date (str, optional): Date associated with the document (format: 'YYYY-MM-DD').

    Headers:
        Cookie: Session cookie for user authentication.

    Returns:
        Response:
            - On GET request:
                - Renders 'inbox_item.html' with the file, preview image, metadata form, and any
                  exact indexed duplicate locations.
                - If the inbox is empty, flashes a message and redirects to the home page.
            - On POST request:
                - If the 'download_item' button is pressed, initiates a file download of the current item.
                - If the metadata form is submitted:
                    - Validates and processes the form data.
                    - Archives the file to the specified location.
                    - Updates the database with the file metadata.
                    - Removes the file from the inbox.
                    - Redirects to '/inbox_item' to process the next file.
                - If an error occurs, flashes an error message and redirects to the home page.

    Usage:
        - Archivists navigate to this endpoint to process files in their inbox.
        - For each file:
            - Preview the file to ensure it's ready for archiving.
            - Optionally download a copy of the file.
            - Enter required metadata such as project number and destination directory.
            - Optionally provide a new filename, notes, or document date.
            - Submit the form to archive the file.
        - The process repeats until all files in the inbox have been processed.

    Raises:
        Redirects with a flash message if:
            - The inbox directory does not exist.
            - No files are left to process in the inbox.
            - An exception occurs during processing.

    Examples:
        Accessing the endpoint:

            GET /inbox_item

        Submitting the form to archive a file:

            POST /inbox_item
            Form Data:
                project_number: "PRJ-2021-001"
                destination_directory: "E5 - Correspondence"
                new_filename: "meeting_minutes.pdf"
                notes: "Archived on 2021-09-15"
                document_date: "2021-09-14"

    """
    
    # import task function here to avoid circular import
    from archives_application.archiver.archiver_tasks import add_file_to_db_task


    def get_no_preview_placeholder_url():
        """
        Selects a no_preview_image from ./static/default to use if no preview image can be generated for the inbox file.
        @return:
        """
        default_files_directory = os.path.join(os.getcwd(), *["archives_application", "static", "default"])
        placeholder_files = [x for x in os.listdir(default_files_directory) if x.lower().startswith("no_preview_image")]
        random_placeholder = random.choice(placeholder_files)
        return flask.url_for(r"static", filename="default/" + random_placeholder)


    try:
        # Setup User inbox
        # First test for existence of inbox
        inbox_path = flask.current_app.config.get("ARCHIVIST_INBOX_LOCATION")
        if not os.path.exists(inbox_path):
            m = "The archivist inbox directory does not exist."
            return utils.FlaskAppUtils.web_exception_subroutine(
                flash_message=m,
                thrown_exception=FileNotFoundError(f"Missing path: {inbox_path}"),
                app_obj=flask.current_app
            )

        user_inbox_path = os.path.join(inbox_path, get_user_handle())
        user_inbox_files = get_current_user_inbox_files()
        if not os.path.exists(user_inbox_path):
            os.makedirs(user_inbox_path)

        # if no files in the user inbox, move a file from the INBOX directory to the user inbox to be processed.
        # This avoids other users from processing the same file, creating errors.
        if not user_inbox_files:
            # A queued file can be hidden while still present on disk. Do not
            # move a same-named general-inbox file over it.
            existing_names = {name.casefold() for name in os.listdir(user_inbox_path)}
            general_inbox_files = [t for t in os.listdir(inbox_path) if
                                   os.path.isfile(os.path.join(inbox_path, t))
                                   and t.casefold() not in existing_names
                                   and not (exclude_filenames(t) or exclude_extensions(t))]

            # if there are no files to archive in either the user inbox or the archivist inbox we will send the user to
            # the homepage.
            if not general_inbox_files:
                flask.flash("No additional inbox files are available to process.", 'info')
                return flask.redirect(flask.url_for('main.home'))

            item_path = os.path.join(inbox_path, general_inbox_files[0])
            shutil.move(item_path, os.path.join(user_inbox_path, general_inbox_files[0]))

        inbox_files = get_current_user_inbox_files()
        arch_file_filename = None
        if inbox_files:
            arch_file_filename = get_current_user_inbox_files()[0]
        else:
            flask.flash("File has disappeared.", 'info')
            return flask.redirect(flask.url_for('main.home'))

        preview_image_url = get_no_preview_placeholder_url()
        # Create the file preview image if it is a pdf
        arch_file_preview_image_path = None
        arch_file_path = os.path.join(user_inbox_path, arch_file_filename)
        str_filepath_extension = lambda pth: pth.split(".")[-1].lower() # function to get the file extension from a path string
        if str_filepath_extension(arch_file_filename) in ['pdf']:
            try:
                arch_file_preview_image_path = create_inbox_preview(arch_file_path, 'pdf')
                preview_image_url = flask.url_for(r"static", filename="temp_files/" + utils.FileServerUtils.split_path(arch_file_preview_image_path)[-1])
            
            except Exception as e:
                m = f"Issue creating preview image for the pdf file, {arch_file_filename}\n(hint: Use 'Upload File' and/or check if the pdf is corrupted.)"
                return utils.FlaskAppUtils.web_exception_subroutine(
                    flash_message=m,
                    thrown_exception=e,
                    app_obj=flask.current_app
                )

        # if the file is a tiff, create a preview image that can be rendered in html
        tiff_file_extensions = ['tif', 'tiff']
        if str_filepath_extension(arch_file_filename) in tiff_file_extensions:
            arch_file_preview_image_path = create_inbox_preview(arch_file_path, str_filepath_extension(arch_file_filename))
            preview_image_url = flask.url_for(r"static", filename="temp_files/" + utils.FileServerUtils.split_path(arch_file_preview_image_path)[-1])

        # If the filetype can be rendered natively in html, copy file as preview of itself if the file is an image
        image_file_extensions = ['jpg', 'jpeg', 'png', 'gif', 'webp', 'svg', 'bmp']
        if str_filepath_extension(arch_file_filename) in image_file_extensions:
            preview_path = create_inbox_preview(arch_file_path, str_filepath_extension(arch_file_filename))
            preview_image_url = flask.url_for(r"static", filename="temp_files/" + utils.FileServerUtils.split_path(preview_path)[-1])

        matching_indexed_file = find_indexed_file_by_path(arch_file_path)
        indexed_archive_locations = []
        if matching_indexed_file:
            matching_locations = db.session.query(FileLocationModel).filter(
                FileLocationModel.file_id == matching_indexed_file.id
            ).order_by(
                FileLocationModel.file_server_directories,
                FileLocationModel.filename,
                FileLocationModel.id,
            ).all()
            indexed_archive_locations = [
                utils.FileServerUtils.user_path_from_db_data(
                    file_server_directories=location.file_server_directories,
                    user_archives_location=flask.current_app.config.get('USER_ARCHIVES_LOCATION'),
                    filename=location.filename,
                )
                for location in matching_locations
            ]
        
        form = archiver_forms.InboxItemForm()
        form.destination_directory.choices = sorted(flask.current_app.config.get('DIRECTORY_CHOICES'))

        # If the flask.session has data previously entered in this form, then re-enter it into the form before rendering
        # it in html.
        if flask.session.get(current_user.email) and flask.session.get(current_user.email).get('inbox_form_data'):
            sesh_data = flask.session.get(current_user.email).get('inbox_form_data')
            form.project_number.data = sesh_data.get('project_number')
            form.destination_path.data = sesh_data.get('destination_path')
            form.notes.data = sesh_data.get('notes')
            form.document_date.data = sesh_data.get('document_date')
            form.new_filename.data = sesh_data.get('new_filename')
            flask.session['inbox_form_data'] = None

    except Exception as e:

        m = "Issue setting up inbox item for archiving: "
        
        # Seems to be bug with the creation of the inbox path if the database (not the inbox host) is started after the application is started
        if type(e) == TypeError:
            m = f"""Issue setting up inbox item for archiving.
            TypeError with unexpected Nonetype object may suggest the application is requiring a restart.
            Addtional info --> Inbox path type: {str(type(flask.current_app.config.get("ARCHIVIST_INBOX_LOCATION")))}, User handle type: {str(type(get_user_handle()))}
            Error:"""
        return utils.FlaskAppUtils.web_exception_subroutine(
            flash_message=m,
            thrown_exception=e,
            app_obj=flask.current_app
        )

    try:
        if form.validate_on_submit():

            # If the user clicked the download button, we send the file to the user, save what data the user has entered,
            # and rerender the page.
            if form.download_item.data:
                # boolean for whether to attempt opening the file in the browser
                file_can_be_opened_in_browser = str_filepath_extension(arch_file_filename) in ['pdf', 'html']
                flask.session[current_user.email]['inbox_form_data'] = form.data
                return flask.send_file(arch_file_path, as_attachment=not file_can_be_opened_in_browser)


            # raise exception if there is not the required fields filled out in the submitted form.
            if not ((form.project_number.data and form.destination_directory.data) or form.destination_path.data):
                raise Exception(
                    "Missing required fields -- either project_number and destination_directory or just a destination_path")

            upload_size = os.path.getsize(arch_file_path)
            archival_filename = arch_file_filename
            if form.new_filename.data:
                archival_filename = utils.FilesUtils.cleanse_filename(form.new_filename.data)
            
            # make sure the archival filename includes the file extension
            file_ext = arch_file_filename.split(".")[-1]
            if not archival_filename.lower().endswith(file_ext.lower()):
                archival_filename = archival_filename + "." + file_ext    

            # strip the project number of any whitespace (in case an archivist adds a space after the project number)
            project_num = form.project_number.data
            if project_num:
                project_num = utils.sanitize_unicode(project_num.strip())
                
            arch_file = ArchivalFile(current_path=arch_file_path, project=project_num,
                                     new_filename=archival_filename, notes=form.notes.data,
                                     destination_dir=form.destination_directory.data,
                                     archives_location=flask.current_app.config.get('ARCHIVES_LOCATION'),
                                     directory_choices=flask.current_app.config.get('DIRECTORY_CHOICES'),
                                     destination_path=form.destination_path.data)
            
            destination_filename = arch_file.assemble_destination_filename()
            # If a user enters a path to destination directory instead of File code and project number...
            if form.destination_path.data:
                app_destination_path = utils.FlaskAppUtils.user_path_to_app_path(path_from_user=form.destination_path.data,
                                                                                 app=flask.current_app)
                arch_file.cached_destination_path = os.path.join(app_destination_path, arch_file.new_filename)
                arch_file.destination_dir = None
                destination_filename = archival_filename

            # archive the file in the destination and attempt to record the archival in the database    
            archiving_successful, archiving_exception = arch_file.archive_in_destination()
            
            # if the file was successfully archived, add the archiving event and the file to the application database
            if archiving_successful:
                try:
                    # if a location path was provided we do not record the filing code
                    recorded_filing_code = arch_file.file_code if not form.destination_path.data else None
                    recorded_destination_path = utils.FileServerUtils.archive_relative_path(
                        arch_file.get_destination_path(),
                        flask.current_app.config.get('ARCHIVES_LOCATION')
                    )

                    # add the archiving event to the database
                    archived_file = ArchivedFileModel(destination_path=recorded_destination_path,
                                                      archivist_id=current_user.id,
                                                      project_number=arch_file.project_number,
                                                      date_archived=datetime.now(),
                                                      document_date=form.document_date.data,
                                                      destination_directory=arch_file.destination_dir,
                                                      file_code=recorded_filing_code,
                                                      file_size=upload_size, notes=arch_file.notes,
                                                      filename=destination_filename)
                    db.session.add(archived_file)
                    db.session.commit()

                    # add the file to the database
                    add_file_kwargs = {'filepath': arch_file.get_destination_path(), 'archiving': True}
                    nq_results = utils.RQTaskUtils.enqueue_new_task(db=db,
                                                                    enqueued_function=add_file_to_db_task,
                                                                    task_kwargs=add_file_kwargs,
                                                                    timeout=None)

                    # make sure that the old file has been removed
                    if os.path.exists(arch_file_path):
                        os.remove(arch_file_path)
                    user_destination_path = utils.FileServerUtils.app_path_to_user_path(
                        arch_file.get_destination_path(),
                        flask.current_app.config.get('ARCHIVES_LOCATION'),
                        flask.current_app.config.get('USER_ARCHIVES_LOCATION')
                    )
                    flask.flash(f'File archived here: \n{user_destination_path}', 'success')

                except Exception as e:
                    # if the file wasn't deleted...
                    if os.path.exists(arch_file_path):
                        flask.flash(
                            f'File archived, but could not remove it from this location:\n{arch_file.current_path}\nException:\n{e.message}',
                            'warning')
                    else:
                        flask.current_app.logger.error(e, exc_info = True)
                        flask.flash(f"An error occured: {e}", 'warning')
                return flask.redirect(flask.url_for('archiver.inbox_item'))
            else:
                message = f'Failed to archive file:{arch_file.current_path} Destination: {arch_file.get_destination_path()} Error:'
                return utils.FlaskAppUtils.web_exception_subroutine(
                    flash_message=message,
                    thrown_exception=archiving_exception,
                    app_obj=flask.current_app
                )

        return flask.render_template('inbox_item.html', title='Inbox', form=form, item_filename=arch_file_filename,
                                     preview_image=preview_image_url,
                                     batch_failures=inbox_batch_failures([arch_file_filename]),
                                     indexed_archive_locations=indexed_archive_locations)

    except Exception as e:
        return utils.FlaskAppUtils.web_exception_subroutine(
            flash_message="Issue archiving document: ",
            thrown_exception=e,
            app_obj=flask.current_app
        )


@archiver.route("/batch_process_inbox", methods=['GET', 'POST'])
@utils.FlaskAppUtils.roles_required(['ADMIN', 'ARCHIVIST'])
def batch_process_inbox():
    """
    Processes multiple files from an archivist's inbox for batch archiving.

    This endpoint lets authorized users (with roles 'ADMIN' or 'ARCHIVIST') archive multiple files
    from their personal inbox directory in one operation. The endpoint first checks that the global
    inbox directory exists and creates a user-specific inbox if needed. It then lists the files available
    (excluding system files) and presents a form for selecting files and providing metadata such as the 
    project number, destination directory, and an optional destination path.

    Request Methods:
    - GET: Renders a form (batch_process_inbox.html) displaying the list of files available for archiving.
    - POST: Processes the form submission. If valid, it enqueues a background task to archive the selected 
            files. When testing parameters are provided (with admin privileges), the task can be executed 
            synchronously and the results returned as JSON.

    Form Fields:
    - items_to_archive (MultiCheckboxField): List of file names from the inbox selected for archiving.
    - project_number (StringField): Project number associated with the archiving process.
    - destination_directory (SelectField): The destination directory code chosen from predefined options.
    - destination_path (StringField, optional): Custom destination path that, if provided, overrides directory selection.

    Returns:
    - On GET: Renders the 'batch_process_inbox.html' template with the inbox processing form.
    - On a successful POST:
        - If testing mode is enabled, returns a JSON response with the task log.
        - Otherwise, flashes a success message and redirects to the same inbox processing page.

    Raises:
    - FileNotFoundError: If the global archivist inbox directory does not exist.
    - Exception: If required form fields are missing or any error occurs during task execution.

    Examples:
    - GET request: Access http://.../batch_process_inbox to load the archive form.
    - POST request: Submit the form with selected files, project_number, and destination parameters to enqueue the archiving task.
    """
    from archives_application.archiver.archiver_tasks import batch_process_inbox_task
    
    def update_session_enqueued_files():
        """Updates the session to remove files that are no longer in the user's inbox from 'files_enqueued_in_batch'."""
        if flask.session.get(current_user.email) and flask.session[current_user.email].get('files_enqueued_in_batch'):
            user_inbox_files = get_current_user_inbox_files(include_enqueued=True)
            enqueued_files = flask.session[current_user.email]['files_enqueued_in_batch']
            updated_enqueued_files = [f for f in enqueued_files if f in user_inbox_files]
            
            # if any files were removed, update the session
            if len(updated_enqueued_files) != len(enqueued_files):
                flask.session[current_user.email]['files_enqueued_in_batch'] = updated_enqueued_files
                flask.session.modified = True
    try:
        # determine if the request is for testing the associated worker task
        testing = is_test_request()

        inbox_path = flask.current_app.config.get("ARCHIVIST_INBOX_LOCATION")
        if not os.path.exists(inbox_path):
            m = "The archivist inbox directory does not exist."
            return utils.FlaskAppUtils.web_exception_subroutine(
                flash_message=m,
                thrown_exception=FileNotFoundError(f"Missing path: {inbox_path}"),
                app_obj=flask.current_app
            )

        user_inbox_path = os.path.join(inbox_path, get_user_handle())
        if not os.path.exists(user_inbox_path):
            os.makedirs(user_inbox_path)

        form = archiver_forms.BatchInboxItemsForm()
        # We need to determine which files ave already been enqueued in a batch archiving process and not include them in the form
        # for the user to select again. We also need to remove any files that have been archived (thus not in the inbox) in a batch 
        # process from the session.
        user_inbox_files = get_current_user_inbox_files()
        update_session_enqueued_files()

        # if not user_inbox_files, return to the home page with a message
        if not user_inbox_files:
            flask.flash("No files in inbox to process.", 'info')
            return flask.redirect(flask.url_for('main.home'))
        
        form.destination_directory.choices = flask.current_app.config.get('DIRECTORY_CHOICES')
        form.items_to_archive.choices = [(f, f) for f in user_inbox_files]

        if form.validate_on_submit():
            if not form.items_to_archive.data:
                raise Exception("No files selected to archive.")
            
            if not ((form.project_number.data and form.destination_directory.data) or form.destination_path.data):
                raise Exception("Missing required fields -- either project_number and destination_directory or just a destination_path")
            
            selected_files = form.items_to_archive.data
            # Serialize reservations for this inbox until the queued task record
            # is committed. The file list is validated again under the lock.
            inbox_key = os.path.normpath(user_inbox_path).casefold()
            if db.session.get_bind().dialect.name == 'postgresql':
                # Acquire an advisory lock on the inbox to prevent concurrent processing.
                db.session.execute(text('SELECT pg_advisory_xact_lock(hashtext(:scope), hashtext(:inbox))'),
                                   {'scope': 'archives_inbox_batch', 'inbox': inbox_key})
            
            # Check for available files in the user's inbox after acquiring the lock.
            available = set(get_current_user_inbox_files(refresh_batches=True))
            if len(set(selected_files)) != len(selected_files) or not set(selected_files) <= available:
                raise ValueError('Some selected files are no longer available; refresh the inbox and try again.')
            batch_info = {'user_id': str(current_user.id), 'inbox_key': inbox_key,
                          'items_to_archived': {name: {'archived': False} for name in selected_files},
                          'errors': []}

            batch_archiving_params = {'user_id': current_user.id,
                                    'inbox_path': user_inbox_path,
                                    'items_to_archive': selected_files,
                                    'project_number': form.project_number.data,
                                    'destination_dir': form.destination_directory.data,
                                    'destination_path': form.destination_path.data,
                                    'notes': form.notes.data}
            
            # if the request is for testing, we will run the task synchronously and return the results as json
            if testing:
                test_task_id = f"{batch_process_inbox_task.__name__}_test_{datetime.now().strftime('%Y%m%d%H%M%S')}"
                new_task_record = WorkerTaskModel(task_id=test_task_id,
                                                  time_enqueued=str(datetime.now()),
                                                  origin='test',
                                                  function_name = batch_process_inbox_task.__name__,
                                                  status= "queued", status_details=batch_info)
                db.session.add(new_task_record)
                db.session.commit()
                batch_archiving_params['queue_id'] = test_task_id
                batch_archiving_log = batch_process_inbox_task(**batch_archiving_params)
                batch_archiving_results = utils.serializable_dict(batch_archiving_log)
                
                testing_params = {'test': str(bool(testing))}
                return flask.redirect(flask.url_for('archiver.batch_process_inbox', values=testing_params))
            
            else:
                nq_results = utils.RQTaskUtils.enqueue_new_task(db=db,
                                                                enqueued_function=batch_process_inbox_task,
                                                                task_kwargs=batch_archiving_params,
                                                                task_info=batch_info,
                                                                record_before_enqueue=True,
                                                                timeout=None)
                message = f"Batch archiving task enqueued (job id: {nq_results['_id']})\nStay clear of the effected files while the operation processes them."
                flask.flash(message, 'success')
                testing_params = None if not testing else {'test': str(bool(testing))}
                return flask.redirect(flask.url_for('archiver.batch_process_inbox', values=testing_params))
    
        testing_params = None if not testing else {'test': str(bool(testing))}
        return flask.render_template('batch_process_inbox.html', title='Batch Process Inbox', form=form,
                                     values=testing_params, batch_failures=inbox_batch_failures(user_inbox_files))
    
    except Exception as e:
        return utils.FlaskAppUtils.web_exception_subroutine(
            flash_message="Error processing batch archiving request: ",
            thrown_exception=e,
            app_obj=flask.current_app
        )


@archiver.route("/api/archived_or_not", methods=['POST'])
def archived_or_not_api():
    """
    API endpoint to determine if the uploaded file via the form exists in the app database.
    
    This function requires a POST request with a file part and 'user' and
    'password' as query parameters for authentication. It checks size and extension
    first, then calculates a hash only when there is a candidate. If an exact match is
    found, it returns the archived file locations in JSON format.

    Returns:
        flask.Response: A JSON response containing the locations if the file is found,
                        a "No file found" with 404 status if the file is not in the database,
                        "Unauthorized" with 401 status if authentication fails,
                        or "No file in request"/"No file selected" with 400 status if the file is missing.
    Raises:
        Exception: An exception is raised when an error occurs during file processing or database querying.
    """
    request_authenticated = False
    user_param = utils.FlaskAppUtils.retrieve_request_param('user', None)
    if user_param:
        password_param = utils.FlaskAppUtils.retrieve_request_param('password')
        user = UserModel.query.filter_by(email=user_param).first()

        if user and bcrypt.check_password_hash(user.password, password_param):
            request_authenticated = True
    
    if not request_authenticated:
        return flask.Response("Unauthorized", status=401)

    temp_path = None
    try:
        if 'file' not in flask.request.files:
            return flask.Response("No file in request", status=400)
        
        uploaded_file = flask.request.files['file']
        if uploaded_file.filename == '':
            return flask.Response("No file selected", status=400)

        # Save file to temporary directory
        filename = uploaded_file.filename
        temp_path = utils.FlaskAppUtils.create_temp_filepath(filename)
        uploaded_file.save(temp_path)

        matching_file = find_indexed_file_by_path(temp_path)
        if not matching_file:
            return flask.Response("File not found in database.", status=404)
        
        locations_query = db.session.query(FileLocationModel).filter(FileLocationModel.file_id == matching_file.id)
        locations_df = utils.FlaskAppUtils.db_query_to_df(locations_query)
        if locations_df.empty:
            return flask.Response("No locations found in database for file.", status=404)
        
        locations_df = generate_filepaths_dataframe(locations_df)
        return flask.jsonify(locations_df['filepath'].to_list())

    except Exception as e:
        return utils.FlaskAppUtils.api_exception_subroutine(response_message="Error processing request: ",
                                        thrown_exception=e)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


@archiver.route("/archived_or_not", methods=['GET', 'POST'])
def archived_or_not():
    """
    Web endpoint for checking if a file is archived, intended for form submissions.

    GET requests render an upload form where users can submit a file to check if it's archived.
    POST requests save the file temporarily, use size and extension to identify possible
    matches, then hash only when necessary for an exact result. If the file is found, an
    HTML table with file locations is returned. Otherwise, a flash message is displayed and
    the user is redirected.

    Returns:
        flask.Response: A rendered template of the upload form on GET,
                        a rendered template with file locations on successful POST,
                        or a redirect with a flash message if the file is not found.
    Raises:
        Exception: An exception is raised when an error occurs during file processing,
                    or querying the database.
    """
    form = archiver_forms.ArchivedOrNotForm()
    if form.validate_on_submit():
        temp_path = None
        try:
            # Save file to temporary directory
            filename = form.upload.data.filename
            temp_path = utils.FlaskAppUtils.create_temp_filepath(filename)
            form.upload.data.save(temp_path)

            matching_file = find_indexed_file_by_path(temp_path)
            if not matching_file:
                flask.flash(f"No matching file found for {filename}", 'info')
                return flask.redirect(flask.url_for('archiver.archived_or_not'))
            
            # Create html table of all locations that match the hash
            locations = db.session.query(FileLocationModel).filter(FileLocationModel.file_id == matching_file.id)
            locations_df = utils.FlaskAppUtils.db_query_to_df(locations)
            if locations_df.empty:
                flask.flash(f"No indexed copies are available for {filename}.", 'info')
                return flask.redirect(flask.url_for('archiver.archived_or_not'))
            
            locations_df = generate_filepaths_dataframe(
                locations_df,
                user_archives_location=flask.current_app.config.get('USER_ARCHIVES_LOCATION'),
            )
            location_table_html = locations_df.to_html()
            return flask.render_template('locations_tables.html', title='Archived Locations',
                                         file_locations_list=[{"filename":filename, "locations_html":location_table_html}])

        except Exception as e:
            return utils.FlaskAppUtils.web_exception_subroutine(
                flash_message="Error looking for instances of file on Server.",
                thrown_exception=e,
                app_obj=flask.current_app
            )
        finally:
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)

    return flask.render_template('archived_or_not.html', title='Determine if File Already Archived', form=form)


def retrieve_location_to_start_scraping():
    """Resume the newest production scrape with a valid saved directory.

    Interrupted tasks are eligible. Enqueue order, rather than update time,
    prevents a later status edit from making an older checkpoint take precedence.
    """
    archives_location = os.path.abspath(flask.current_app.config["ARCHIVES_LOCATION"])
    scrapes = db.session.query(WorkerTaskModel).filter(
        WorkerTaskModel.function_name == "scrape_file_data_task",
        WorkerTaskModel.origin != "test",
        WorkerTaskModel.status_details.isnot(None),
    ).order_by(db.desc(WorkerTaskModel.time_enqueued), db.desc(WorkerTaskModel.id))
    for scrape in scrapes.yield_per(50):
        details = scrape.status_details
        if not isinstance(details, dict):
            continue
        saved = details.get("Next Start Location")
        if not isinstance(saved, str) or not saved:
            continue
        # Relative checkpoints remain usable when the share's mount changes.
        location = os.path.abspath(os.path.join(archives_location, saved.replace("\\", os.sep)))
        try:
            if os.path.commonpath([archives_location, location]) != archives_location:
                continue
        except ValueError:
            continue
        while location != archives_location and not os.path.isdir(location):
            location = os.path.dirname(location)
        return location
    return archives_location

    
@archiver.route("/scrape_files", methods=['GET', 'POST'])
@archiver.route("/api/scrape_files", methods=['GET', 'POST'])
def scrape_files():
    """Initiates the scraping of file data from the archives server.

    This endpoint starts a background task to scrape files from the archives server, reconcile database records,
    and update the database with any new files found. It's used for keeping the database in sync with the file server.

    Args:
        None

    Query Parameters:
        start_path (str, optional): The server path from which to start scraping files. Defaults to the root archive path.
        scrape_time (int, optional): The duration in minutes for which the scraping task should run. Defaults to 60 minutes.
        recursive (bool, optional): Whether to recursively scrape subdirectories. Defaults to True.

    Headers:
        Content-Type (str): Should be 'application/x-www-form-urlencoded' or 'application/json'.
        Cookie: Session cookie for user authentication.
        Note: Request parameters can either be sent in the URL query parameters or in the request headers.

    Returns:
        Response:
            - On GET request:
                - Renders 'scrape_files.html' template with a form to initiate scraping.
            - On POST request:
                - Enqueues a background task to scrape files starting from the specified path.
                - Displays a flash message indicating that the scraping task has started.
                - Redirects to the home page.

    Usage:
        - Users access this endpoint to synchronize the application's database with the file server.
        - Parameters can be provided either via URL query parameters or in the request headers.
        - On the GET request, the user is presented with a form to confirm the initiation of the scraping process.
        - On form submission (POST request), the scraping task is added to the task queue and runs in the background.
        - The endpoint ensures that any new files added to the server are recorded in the database.

    Raises:
        Redirects with a flash message if:
            - An error occurs while initiating the scraping task.

    Examples:
        Accessing the endpoint:

            GET /scrape_files

        Initiating scraping with URL parameters:

            POST /scrape_files?start_path=/archives/project&scrape_time=30&recursive=false

        Initiating scraping with headers:

            POST /scrape_files
            Headers:
                Start-Path: /archives/project
                Recursive: false

        Submitting the form to start scraping:

            POST /scrape_files
            Form Data:
                submit: "Start Scraping"

    """
    # import task here to avoid circular import
    from archives_application.archiver.archiver_tasks import scrape_file_data_task
    
    # Check if the request includes user credentials or is from a logged in user. 
    # User needs to have ADMIN role.
    request_is_authenticated = False
    scrape_location = None
    user_param = utils.FlaskAppUtils.retrieve_request_param('user', None)
    if user_param:
        password_param = utils.FlaskAppUtils.retrieve_request_param('password')
        user = UserModel.query.filter_by(email=user_param).first()

        # If there is a matching user to the request parameter, the password matches and that account has admin role...
        if user \
            and bcrypt.check_password_hash(user.password, password_param) \
            and utils.FlaskAppUtils.has_admin_role(user):
            request_is_authenticated = True
            scrape_location = utils.FlaskAppUtils.retrieve_request_param('start_path', None)

    elif current_user:
        if current_user.is_authenticated \
            and utils.FlaskAppUtils.has_admin_role(current_user):
            request_is_authenticated = True

    # If the request is authenticated, we can proceed to enqueue the task.
    if request_is_authenticated:
        try:
            # Retrieve scrape parameters
            scrape_location = utils.FlaskAppUtils.retrieve_request_param('start_path', None)
            if not scrape_location:
                scrape_location = retrieve_location_to_start_scraping()
            elif not os.path.isabs(scrape_location):
                scrape_location = utils.FlaskAppUtils.user_path_to_app_path(scrape_location, flask.current_app)

            scrape_time = 60  # default scrape time measured in minutes
            file_server_root_index = len(utils.FileServerUtils.split_path(flask.current_app.config.get("ARCHIVES_LOCATION")))
            if utils.FlaskAppUtils.retrieve_request_param('scrape_time', None):
                scrape_time = int(utils.FlaskAppUtils.retrieve_request_param('scrape_time'))
            if scrape_time <= 0:
                return flask.Response("scrape_time must be a positive number of minutes", status=400)
            scrape_time = timedelta(minutes=scrape_time)
            # Create our own job id to pass to the task so it can manipulate and query its own representation 
            # in the database and key-value store.
            scrape_job_id = f"{scrape_file_data_task.__name__}_{datetime.now().strftime(r'%Y%m%d%H%M%S')}" 
            scrape_params = {"archives_location": flask.current_app.config.get("ARCHIVES_LOCATION"),
                             "start_location": scrape_location,
                             "file_server_root_index": file_server_root_index,
                             "exclusion_functions": [exclude_extensions, exclude_filenames],
                             "scrape_time": scrape_time,
                             "queue_id": scrape_job_id}
            
            # set the result_ttl to 12 hours (43200 seconds) so that the results are not deleted from the key-value store
            nq_call_kwargs = {'result_ttl': 43200}
            nq_results = utils.RQTaskUtils.enqueue_new_task(db=db,
                                                            enqueued_function=scrape_file_data_task,
                                                            task_kwargs=scrape_params,
                                                            enqueue_call_kwargs=nq_call_kwargs,
                                                            timeout=int(scrape_time.total_seconds()) + 300) # add operation buffer to ensure task completion
            
            nq_results = {"enqueueing_results": utils.serializable_dict(nq_results),
                          "scrape_task_params": utils.serializable_dict(scrape_params)}
            return flask.Response(json.dumps(nq_results), status=200)

        except Exception as e:
            mssg = "Error enqueuing task"
            if e.__class__.__name__ == "ConnectionError":
                mssg = "Error connecting to the key-value store. Is the service running?"
            return utils.FlaskAppUtils.api_exception_subroutine(response_message=mssg, thrown_exception=e)   
        
    return flask.Response("Unauthorized", status=401)


@archiver.route("/test/scrape_files", methods=['GET', 'POST'])
@utils.FlaskAppUtils.roles_required(['ADMIN'])
def test_scrape_files():
    """Tests the file scraping functionality in a controlled environment.

    This endpoint allows administrators to test the file scraping process without affecting the production environment.
    It initiates a scraping task that runs synchronously, providing immediate feedback on the scraping process.

    Args:
        None

    Query Parameters:
        start_path (str, optional): The server path from which to start scraping files. Defaults to the root archive path.
        recursive (bool, optional): Whether to recursively scrape subdirectories. Defaults to True.

    Headers:
        Content-Type (str): Should be 'application/x-www-form-urlencoded' or 'application/json'.
        Cookie: Session cookie for user authentication.
        Note: Request parameters can either be sent in the URL query parameters or in the request headers.

    Returns:
        Response:
            - On GET request:
                - Renders 'test_scrape_files.html' template with a form to initiate the test scraping.
            - On POST request:
                - Initiates a synchronous scraping task starting from the specified path.
                - Displays the results of the scraping task on the same page.

    Usage:
        - Administrators access this endpoint to test the file scraping functionality.
        - Parameters can be provided either via URL query parameters or in the request headers.
        - On the GET request, the user is presented with a form to confirm the initiation of the test scraping process.
        - On form submission (POST request), the scraping task runs synchronously and the results are displayed.

    Raises:
        Redirects with a flash message if:
            - An error occurs while initiating the scraping task.

    Examples:
        Accessing the endpoint:

            GET /test/scrape_files

        Initiating test scraping with URL parameters:

            POST /test/scrape_files?start_path=/archives/project&recursive=false

        Initiating test scraping with headers:

            POST /test/scrape_files
            Headers:
                Start-Path: /archives/project
                Recursive: false

        Submitting the form to start test scraping:

            POST /test/scrape_files
            Form Data:
                submit: "Start Test Scraping"

    """
    # import task here to avoid circular import
    from archives_application.archiver.archiver_tasks import scrape_file_data_task

    # Retrieve scrape parameters
    scrape_location = retrieve_location_to_start_scraping()
    scrape_time = 8
    file_server_root_index = len(utils.FileServerUtils.split_path(flask.current_app.config.get("ARCHIVES_LOCATION")))
    if utils.FlaskAppUtils.retrieve_request_param('scrape_time'):
        scrape_time = int(utils.FlaskAppUtils.retrieve_request_param('scrape_time'))
    scrape_time = timedelta(minutes=scrape_time)
    
    # Record test task in database
    scrape_job_id = f"{scrape_file_data_task.__name__}_test_{datetime.now().strftime(r'%Y%m%d%H%M%S')}" 
    new_task_record = WorkerTaskModel(task_id=scrape_job_id, time_enqueued=str(datetime.now()), origin="test",
                        function_name=scrape_file_data_task.__name__, status="queued")
    db.session.add(new_task_record)
    db.session.commit()

    scrape_params = {"archives_location": flask.current_app.config.get("ARCHIVES_LOCATION"),
                     "start_location": scrape_location,
                     "file_server_root_index": file_server_root_index,
                     "exclusion_functions": [exclude_extensions, exclude_filenames],
                     "scrape_time": scrape_time,
                     "queue_id": scrape_job_id}
    scrape_results = scrape_file_data_task(**scrape_params)
    
    # prepare scrape results for JSON serialization
    scrape_params.pop("exclusion_functions") # remove exclusion_fuctions from scrape_params because it is not JSON serialable
    scrape_params["scrape_time"] = str(scrape_params["scrape_time"])
    scrape_dict = {"scrape_results": scrape_results, "scrape_params": scrape_params}
    return flask.Response(json.dumps(scrape_dict), status=200)


@archiver.route("/confirm_file_locations", methods=['GET', 'POST'])
def confirm_db_file_locations():
    """
    This function will confirm that the file locations in the database are still valid.
    """
    # import task here to avoid circular import
    from archives_application.archiver.archiver_tasks import confirm_file_locations_task
    
    # Check if the request includes user credentials or is from a logged in user. 
    # User needs to have ADMIN role.
    request_is_authenticated = False
    user_param = utils.FlaskAppUtils.retrieve_request_param('user', None)
    if user_param:
        password_param = utils.FlaskAppUtils.retrieve_request_param('password')
        user = UserModel.query.filter_by(email=user_param).first()

        # If there is a matching user to the request parameter, the password matches and that account has admin role...
        if user \
            and bcrypt.check_password_hash(user.password, password_param) \
            and utils.FlaskAppUtils.has_admin_role(user):
            request_is_authenticated = True

    elif current_user:
        if current_user.is_authenticated \
            and utils.FlaskAppUtils.has_admin_role(current_user):
            request_is_authenticated = True
    
    if request_is_authenticated:
        try:
            confirming_time = 10
            if utils.FlaskAppUtils.retrieve_request_param('confirming_time'):
                confirming_time = int(utils.FlaskAppUtils.retrieve_request_param('confirming_time'))
            if confirming_time <= 0:
                return flask.Response("confirming_time must be a positive number of minutes", status=400)
            
            confirming_time = timedelta(minutes=confirming_time)
            confirm_params = {"archive_location": flask.current_app.config.get("ARCHIVES_LOCATION"),
                              "confirming_time": confirming_time}
            nq_results = utils.RQTaskUtils.enqueue_new_task(db=db,
                                                            enqueued_function=confirm_file_locations_task,
                                                            task_kwargs=confirm_params,
                                                            timeout=int(confirming_time.total_seconds()) + 600)
            
            # prepare task enqueueing info for JSON serialization
            nq_results = utils.serializable_dict(nq_results)
            confirm_params['confirming_time'] = str(confirm_params['confirming_time'])
            confirm_dict = {"enqueueing_results": nq_results, "confirmation_task_params": confirm_params}
            return flask.Response(json.dumps(confirm_dict), status=200)

        except Exception as e:
            mssg = "Error enqueuing task"
            if e.__class__.__name__ == "ConnectionError":
                mssg = "Error connecting to the key-value store. Is the service running?"
            return utils.FlaskAppUtils.api_exception_subroutine(response_message=mssg, thrown_exception=e)
    
    return flask.Response("Unauthorized", status=401)


@archiver.route("/test/confirm_files", methods=['GET', 'POST'])
@utils.FlaskAppUtils.roles_required(['ADMIN'])
def test_confirm_files():
    """Confirms the existence of files in the database by checking their locations on the server.

    This endpoint initiates a background task to verify that files recorded in the database still exist at their specified locations on the server. It updates the database to reflect the current status of each file.

    Args:
        None

    Query Parameters:
        confirming_time (int, optional): The time in minutes to spend confirming file locations. Defaults to 10 minutes.

    Headers:
        Content-Type (str): Should be 'application/x-www-form-urlencoded' or 'application/json'.
        Cookie: Session cookie for user authentication.
        Note: Request parameters can either be sent in the URL query parameters or in the request headers.

    Returns:
        Response:
            - On GET request:
                - Renders 'confirm_file_locations.html' template with a form to initiate the confirmation process.
            - On POST request:
                - Enqueues a background task to confirm file locations.
                - Displays a flash message indicating that the confirmation task has started.
                - Redirects to the home page.

    Usage:
        - Users access this endpoint to verify the existence of files recorded in the database.
        - Parameters can be provided either via URL query parameters or in the request headers.
        - On the GET request, the user is presented with a form to confirm the initiation of the confirmation process.
        - On form submission (POST request), the confirmation task is added to the task queue and runs in the background.
        - The endpoint ensures that the database reflects the current status of each file.

    Raises:
        Redirects with a flash message if:
            - An error occurs while initiating the confirmation task.

    Examples:
        **Accessing the Scraping Form:**

            GET /confirm_file_locations

        **Initiating Scraping with Form Data:**

            POST /confirm_file_locations
            Form Data:
                scrape_location: "/archives/project2023"
                recursive: "True"

        **Initiating Test Scraping via Query Parameters:**

            POST /confirm_file_locations?test=true
            Form Data:
                scrape_location: "/archives/project2023"
                recursive: "False"

        **Initiating Test Scraping via Headers:**

            POST /confirm_file_locations
            Headers:
                Test: true
            Form Data:
                scrape_location: "/archives/project2023"
                recursive: "True"

    """

    from archives_application.archiver.archiver_tasks import confirm_file_locations_task

    try:
        # Record test task in database
        confirm_job_id = f"{confirm_file_locations_task.__name__}_test_{datetime.now().strftime(r'%Y%m%d%H%M%S')}" 
        new_task_record = WorkerTaskModel(task_id=confirm_job_id, time_enqueued=str(datetime.now()), origin="test",
                            function_name=confirm_file_locations_task.__name__, status="queued")
        db.session.add(new_task_record)
        db.session.commit()
    
        confirmation_params = {"archive_location": flask.current_app.config.get("ARCHIVES_LOCATION"),
                               "confirming_time": timedelta(minutes=3),
                               "queue_id": confirm_job_id}
        confirm_results = confirm_file_locations_task(**confirmation_params)
        confirmation_params['confirming_time'] = str(confirmation_params['confirming_time'])
        confirm_dict = {"confirmation_results": confirm_results, "confirmation_params": confirmation_params}
        return flask.Response(json.dumps(confirm_dict), status=200)
    
    except Exception as e:
        flask.current_app.logger.exception("Confirm file locations failed")
        flask.flash(f"Confirm file locations error: {e}", 'warning')
        return flask.redirect(flask.url_for('main.home'))


@archiver.route("/dir_contents_summary", methods=['GET', 'POST'])
def dir_contents_summary():
    """
    Render a directory contents summary table for the requested path.
    """
    form = archiver_forms.DirContentsSummaryForm()
    user_path = None

    if flask.request.method == 'GET' and utils.FlaskAppUtils.retrieve_request_param('path'):
        user_path = utils.FlaskAppUtils.retrieve_request_param('path')
    elif form.validate_on_submit():
        user_path = form.path.data
    elif flask.request.method == 'POST':
        return flask.render_template('dir_contents_summary_form.html', title='Directory Contents Summary', form=form)
    else:
        return flask.render_template('dir_contents_summary_form.html', title='Directory Contents Summary', form=form)

    try:
        summary_df, current_files_df, _, context = _build_dir_contents_summary_df(user_path=user_path)
        summary_table_html = None if summary_df.empty else utils.html_table_from_df(
            df=summary_df,
            html_columns=['Name']
        )
        
        # Apply 300-file safety cap for HTML rendering
        files_exceed_limit = len(current_files_df) > 300
        current_files_table_html = None
        if not current_files_df.empty:
            if not files_exceed_limit:
                current_files_display_df = current_files_df.copy()
                current_files_display_df["Filename"] = current_files_display_df.apply(
                    lambda row: (
                        f'<a href="{html.escape(flask.url_for("archiver.file_info", file_hash=row["_file_hash"]), quote=True)}">'
                        f'{html.escape(str(row["Filename"]))}</a>'
                    ),
                    axis=1,
                )
                current_files_display_df.drop(columns=["_file_hash"], inplace=True)
                current_files_table_html = utils.html_table_from_df(
                    df=current_files_display_df,
                    html_columns=["Filename"],
                )
                current_files_table_html = current_files_table_html.replace(
                    '<th>Extracted Text Length (characters)</th>',
                    '<th>Extracted Text Length (characters) '
                    '<span title="Number of extracted-text characters stored in the database for this file.\nBlank if no text has been stored." '
                    'style="cursor: help; font-weight: normal;">&#9432;</span></th>'
                )
        
        context['files_exceed_limit'] = files_exceed_limit
        context['current_files_count'] = len(current_files_df)
        
        return flask.render_template(
            'dir_contents_summary.html',
            title='Directory Contents Summary',
            summary_table_html=summary_table_html,
            current_files_table_html=current_files_table_html,
            **context
        )
    except Exception as e:
        return utils.FlaskAppUtils.web_exception_subroutine(
            flash_message="Error building directory contents summary: ",
            thrown_exception=e,
            app_obj=flask.current_app
        )


@archiver.route("/dir_contents_summary/download", methods=['GET'])
def dir_contents_summary_download():
    """
    Download the current directory contents summary as a multi-sheet Excel file.
    """
    user_path = utils.FlaskAppUtils.retrieve_request_param('path')
    if not user_path:
        flask.flash("Please provide a directory path to download.", 'warning')
        return flask.redirect(flask.url_for('archiver.dir_contents_summary'))

    try:
        summary_df, current_files_df, all_recursive_files_df, _ = _build_dir_contents_summary_df(user_path=user_path)

        child_directories_df = summary_df.copy()
        if not child_directories_df.empty and 'Name' in child_directories_df.columns:
            child_directories_df['Name'] = child_directories_df['Name'].replace(r'<a [^>]*>', '', regex=True)
            child_directories_df['Name'] = child_directories_df['Name'].replace('</a>', '', regex=False)

        current_directory_files_df = current_files_df.drop(columns=["_file_hash"], errors="ignore").copy()

        recursive_files_df = all_recursive_files_df.copy()
        if not recursive_files_df.empty and 'Size Bytes' in recursive_files_df.columns:
            recursive_files_df.sort_values(by='Size Bytes', ascending=False, inplace=True)

        filename = utils.spreadsheet_download_name("dir_contents_summary")
        output = io.BytesIO()

        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            child_directories_df.to_excel(writer, index=False, sheet_name='Child Directories')
            current_directory_files_df.to_excel(writer, index=False, sheet_name='Files in Current Dir')
            recursive_files_df.to_excel(writer, index=False, sheet_name='All Files Recursive')

        output.seek(0)
        return flask.send_file(
            output,
            download_name=filename,
            as_attachment=True,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
    except Exception as e:
        return utils.FlaskAppUtils.web_exception_subroutine(
            flash_message="Error downloading directory contents summary: ",
            thrown_exception=e,
            app_obj=flask.current_app
        )


def _archive_search_api_error(status_code: int, message: str):
    """Return a consistent JSON error response for the archives search API."""
    return flask.jsonify({"error": message}), status_code


def _archive_search_api_user(payload: dict):
    """Authenticate an API caller using the application's existing user/password pattern."""
    credentials_supplied = "user" in payload or "password" in payload
    if credentials_supplied:
        user_email = payload.get("user")
        password = payload.get("password")
        if not isinstance(user_email, str) or not isinstance(password, str):
            return None

        user = UserModel.query.filter_by(email=user_email).first()
        if user and user.password and bcrypt.check_password_hash(user.password, password):
            return user
        return None

    if current_user.is_authenticated:
        return current_user
    return None


@archiver.route("/api/archives_search", methods=["POST"])
def archives_search_api():
    """Search indexed archives and return canonical file-level JSON results.

    ``POST /api/archives_search`` is the programmatic counterpart to the HTML
    ``/archives_search`` workflow. It searches indexed filenames, directory
    paths, extracted document text, or a combination of those sources. Search
    results are grouped by file hash: a file stored at several archive locations
    is returned once rather than once per location.

    Authentication:
        Send ``user`` and ``password`` in the JSON request body, using an
        existing application user account. A request made with an authenticated
        application session may omit those fields. Missing or invalid credentials
        return ``401``. The endpoint records successful and failed executions in
        ``archive_search_runs`` with ``request_source`` set to ``"api"``.

    Request format:
        The endpoint accepts only ``POST`` requests with
        ``Content-Type: application/json``. The JSON body must be an object and
        may contain only these fields:

        - ``user`` (string, conditionally required): Application user email.
          Supply it with ``password`` unless using an authenticated browser
          session.
        - ``password`` (string, conditionally required): Password for ``user``.
        - ``query_text`` (string, required): Non-empty PostgreSQL web-search
          query. The default maximum is 1,000 characters; deployments may change
          it with ``ARCHIVE_SEARCH_API_QUERY_MAX_LENGTH``.
        - ``search_mode`` (string, optional; default ``"combined"``):
          ``"filename_only"`` searches filenames, ``"filepath"`` searches file
          names and indexed directory paths, ``"content"`` searches extracted
          document-text chunks, and ``"combined"`` searches filename/path and
          content, labelling a result's source as ``"filename/path"``,
          ``"content"``, or ``"both"``.
        - ``scope_type`` (string, optional; default ``"all"``): One of
          ``"all"``, ``"location"``, ``"project"``, or ``"caan"``.
        - ``scope_value`` (string, conditionally required): Required for
          ``location``, ``project``, and ``caan`` scopes; omit it for ``all``.
          A location may be a user-facing Windows/UNC archive path or a
          Records-relative database prefix. Project scopes resolve through
          ``projects.file_server_location``; CAAN scopes resolve through linked
          projects in ``project_caans``.
        - ``extensions`` (string, optional): Comma-separated extension filters,
          for example ``"pdf,docx,tif"``. Leading periods are normalized away.
          Omit or use an empty string to search all extensions. The default
          maximum string length is 500 characters, configurable through
          ``ARCHIVE_SEARCH_API_EXTENSIONS_MAX_LENGTH``.
        - ``limit`` (integer, optional): Maximum number of returned canonical
          files. It defaults to the configured API limit and must be between 1
          and that limit. The endpoint will never return more than 3,000 files;
          deployments may set a lower limit with
          ``ARCHIVE_SEARCH_API_RESULT_LIMIT``.

    Response schema:
        A completed search, including one with no matches, returns ``200`` and
        this object shape::

            {
              "search_run_id": 123,              // integer or null
              "query_text": "soil report",       // string
              "search_mode": "combined",         // string
              "extensions": ["pdf", "docx"],     // normalized strings
              "scope": {
                "type": "project",               // resolved scope type
                "display_value": "P12345",        // string
                "resolved_prefixes": ["Projects/P12345"]
              },
              "results": [/* result objects, ordered by rank */],
              "returned_result_count": 1,          // integer
              "result_limit": 100,                 // integer
              "limit_hit": false,                  // boolean
              "coverage": {/* scope-level index/extraction counts */},
              "messages": [],                      // informational strings
              "warnings": []                       // caution strings
            }

        ``search_run_id`` is null only if telemetry persistence failed; it does
        not mean that the search itself failed. ``limit_hit`` is true when the
        returned count reaches ``result_limit``; callers should narrow the query
        or scope when they need a more complete result set.

        Each object in ``results`` has this shape::

            {
              "result_rank": 1,
              "file_hash": "canonical-file-hash",
              "filename": "Geotechnical Report.pdf",
              "extension": "pdf",
              "size_bytes": 1048576,
              "primary_location": "\\\\server\\Records\\Projects\\P12345\\Geotechnical Report.pdf",
              "additional_location_count": 2,
              "match_source": "both",
              "content_rank": 0.42,
              "filepath_rank": 0.19,
              "matching_chunks": 3,
              "snippet": "...plain-text document excerpt...",
              "text_status": "content_searchable",
              "text_length": 12540
            }

        ``primary_location`` **is a user-facing path**. It is produced with the
        configured ``USER_ARCHIVES_LOCATION`` mapping and includes the filename,
        so it can be shown to a user or used to locate the file in the archive.
        It is an empty string only when the index has no location for that file.
        The response intentionally does not return every duplicate location;
        ``additional_location_count`` reports how many more locations exist.
        ``scope.resolved_prefixes``, in contrast, are Records-relative database
        prefixes used to execute the search and should not be presented as
        user-facing paths.

        ``content_rank`` and ``filepath_rank`` are numbers when that retrieval
        source matched and null otherwise. ``snippet`` is a plain-text excerpt
        for content matches and is empty for filename/path-only matches or
        files with active text suppression. Suppressed files retain matching,
        ranking, and metadata. Search and coverage require an indexed location;
        retained identities without locations are excluded.
        ``text_status`` describes extraction coverage, such as
        ``content_searchable``, ``image_ocr_searchable``,
        ``text_extracted_not_chunked``, ``empty_or_thin_text``,
        ``extraction_failed``, or ``not_attempted``. ``coverage`` contains the
        analogous scope-level counts, including files in scope, files with FTS
        chunks, extraction failures, thin text, and content-searchable files.

    Errors:
        - ``400``: Missing, malformed, unsupported, or over-limit JSON fields.
          Unknown request fields are rejected.
        - ``401``: Missing or invalid credentials.
        - ``415``: Missing or non-JSON ``Content-Type``.
        - ``500``: Invalid endpoint configuration or an unexpected search error.

    Examples:
        **Full-corpus combined search**

        ::

            POST /api/archives_search
            Content-Type: application/json

            {
              "user": "archivist@example.edu",
              "password": "example-password",
              "query_text": "soil report",
              "search_mode": "combined",
              "scope_type": "all",
              "extensions": "pdf,docx",
              "limit": 100
            }

        **Project-scoped document-text search**

        ::

            POST /api/archives_search
            Content-Type: application/json

            {
              "user": "archivist@example.edu",
              "password": "example-password",
              "query_text": "geotechnical recommendations",
              "search_mode": "content",
              "scope_type": "project",
              "scope_value": "P12345",
              "extensions": "pdf",
              "limit": 25
            }

    Notes:
        Full-corpus document-content searches can be substantially slower than
        scoped or filename-only searches. Configure API-client, development
        server, and production proxy timeouts accordingly.
    """
    if not flask.request.is_json:
        return _archive_search_api_error(415, "Content-Type must be application/json.")

    try:
        payload = flask.request.get_json()
    except Exception:
        return _archive_search_api_error(400, "Request body must contain valid JSON.")

    if not isinstance(payload, dict):
        return _archive_search_api_error(400, "The JSON request body must be an object.")

    request_user = _archive_search_api_user(payload)
    if request_user is None:
        return _archive_search_api_error(401, "Unauthorized.")

    try:
        query_max_length = int(
            flask.current_app.config.get("ARCHIVE_SEARCH_API_QUERY_MAX_LENGTH", 1000)
        )
        extensions_max_length = int(
            flask.current_app.config.get("ARCHIVE_SEARCH_API_EXTENSIONS_MAX_LENGTH", 500)
        )
        configured_result_limit = int(
            flask.current_app.config.get("ARCHIVE_SEARCH_API_RESULT_LIMIT", 3000)
        )
        if (
            query_max_length < 1
            or extensions_max_length < 0
            or configured_result_limit < 1
        ):
            raise ValueError("Archive search API limits must be non-negative.")
        result_limit_maximum = min(configured_result_limit, 3000)
        search_request = archive_search_service.ArchiveSearchRequest.from_api_payload(
            payload=payload,
            query_max_length=query_max_length,
            extensions_max_length=extensions_max_length,
        )
        result_limit = archive_search_service.archive_search_api_result_limit(
            payload=payload,
            maximum_limit=result_limit_maximum,
        )
    except archive_search_service.ArchiveSearchAPIValidationError as error:
        return _archive_search_api_error(400, str(error))
    except (TypeError, ValueError):
        flask.current_app.logger.error("Invalid archive search API configuration", exc_info=True)
        return _archive_search_api_error(500, "Archive search API is misconfigured.")

    try:
        search_run = archive_search_service.ArchiveSearchRun(
            search_request=search_request,
            app=flask.current_app,
            file_limit=result_limit,
            user_id=request_user.id,
            request_source="api",
        )
        search_data = search_run.execute()
        return flask.jsonify(
            archive_search_service.build_archive_search_api_response(
                search_data=search_data,
                search_run_id=search_run.record_id,
                result_limit=result_limit,
            )
        )
    except Exception:
        flask.current_app.logger.error("Archive search API request failed", exc_info=True)
        return _archive_search_api_error(500, "Unable to complete archive search.")


ARCHIVE_SEARCH_URL_PARAMETERS = frozenset({
    "search_term", "search_mode", "scope_type", "location_scope",
    "project_number", "caan", "file_extension",
    "refresh",
})


def _archive_search_url_parameters(form):
    """Build a compact URL from the validated archive search form."""
    parameters = {"search_term": form.search_term.data.strip()}
    if form.search_mode.data != "combined":
        parameters["search_mode"] = form.search_mode.data
    scope_type = form.scope_type.data or "all"
    if scope_type != "all":
        parameters["scope_type"] = scope_type
        scope_field = {
            "location": "location_scope",
            "project": "project_number",
            "caan": "caan",
        }[scope_type]
        parameters[scope_field] = getattr(form, scope_field).data.strip()
    extensions = (form.file_extension.data or "").strip()
    if extensions:
        parameters["file_extension"] = extensions
    return parameters


def _download_archive_search_workbook(query_args):
    """Serve a temporary workbook identified by its validated run timestamp."""
    try:
        utils.FlaskAppUtils.validate_unique_query_parameters(query_args, {"timestamp"})
    except utils.RequestParameterValidationError:
        return flask.Response("Invalid archive search workbook timestamp.", status=400)
    timestamp = query_args["timestamp"]
    if not archive_search_service.valid_workbook_timestamp(timestamp):
        return flask.Response("Invalid archive search workbook timestamp.", status=400)
    try:
        xlsx_filepath = archive_search_service.archive_search_workbook_path(timestamp)
        if os.path.exists(xlsx_filepath):
            return flask.send_file(
                xlsx_filepath,
                as_attachment=True,
                mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            )
        return flask.Response(
            "These archive search results are no longer available. Please rerun the search.",
            status=404,
        )
    except Exception as error:
        return utils.FlaskAppUtils.web_exception_subroutine(
            flash_message="Error retrieving archive search results",
            thrown_exception=error,
            app_obj=flask.current_app,
        )


@archiver.route("/file_search", methods=['GET', 'POST'])
@archiver.route("/archives_search", methods=['GET', 'POST'])
def archives_search():
    """
    Archive search workflow.

    ``/archives_search`` is the canonical endpoint. ``/file_search`` remains
    as a compatibility route and serves this same workflow.
    """
    is_get = flask.request.method == "GET"
    form = (
        archiver_forms.ArchiveSearchForm(formdata=flask.request.args, meta={"csrf": False})
        if is_get else archiver_forms.ArchiveSearchForm()
    )
    html_file_limit = int(flask.current_app.config.get("ARCHIVE_SEARCH_HTML_LIMIT", 300))
    excel_file_limit = int(flask.current_app.config.get("ARCHIVE_SEARCH_EXCEL_LIMIT", 3000))

    if is_get and 'timestamp' in flask.request.args:
        return _download_archive_search_workbook(flask.request.args)

    if not is_get:
        if form.validate_on_submit():
            return flask.redirect(flask.url_for(
                'archiver.archives_search', **_archive_search_url_parameters(form)
            ))
        return flask.render_template(
            "archive_search.html", form=form,
            html_file_limit=html_file_limit, excel_file_limit=excel_file_limit,
        )

    if not flask.request.args:
        return flask.render_template(
            "archive_search.html", form=form,
            html_file_limit=html_file_limit, excel_file_limit=excel_file_limit,
        )
    try:
        utils.FlaskAppUtils.validate_unique_query_parameters(
            flask.request.args, ARCHIVE_SEARCH_URL_PARAMETERS
        )
    except utils.RequestParameterValidationError:
        return flask.Response("Invalid archive search parameters.", status=400)
    if 'refresh' in flask.request.args and flask.request.args['refresh'] != '1':
        return flask.Response("Invalid archive search refresh value.", status=400)
    if (len(flask.request.args.get('search_term', '')) > 1000
            or len(flask.request.args.get('file_extension', '')) > 500
            or any(len(flask.request.args.get(key, '')) > 2048
                   for key in ('location_scope', 'project_number', 'caan'))):
        return flask.Response("Archive search parameter is too long.", status=400)
    if not form.validate():
        return flask.render_template(
            "archive_search.html", form=form,
            html_file_limit=html_file_limit, excel_file_limit=excel_file_limit,
        ), 400
    try:
        search_request = archive_search_service.ArchiveSearchRequest.from_form(form)
        page = archive_search_service.prepare_archive_search_page(
            search_request=search_request,
            app=flask.current_app,
            html_file_limit=html_file_limit,
            excel_file_limit=excel_file_limit,
            user_id=current_user.id if current_user.is_authenticated else None,
            refresh=flask.request.args.get('refresh') == '1',
        )
        response = flask.make_response(flask.render_template(
            "archive_search_results.html",
            form=form,
            search=page.search,
            timestamp=page.timestamp,
            export_available=page.export_available,
            generated_at=page.generated_at,
            expires_at=page.expires_at,
            cache_hit=page.cache_hit,
            fresh_search_url=flask.url_for(
                'archiver.archives_search', **_archive_search_url_parameters(form), refresh='1'
            ),
            hide_sidebar=True
        ))
        # Application expiration and explicit refresh must remain authoritative;
        # intermediary/browser page caches cannot substitute their own freshness.
        response.headers['Cache-Control'] = 'private, no-store'
        return response
    except Exception as e:
        return utils.FlaskAppUtils.web_exception_subroutine(
            flash_message="Error processing archive search",
            thrown_exception=e,
            app_obj=flask.current_app
        )
            

@archiver.route("/api/scrape_location", methods=['GET', 'POST'])
@archiver.route("/scrape_location", methods=['GET', 'POST'])
def scrape_location():
    """Initiates scraping of a specific file server location to synchronize with the database.

    This endpoint allows administrators to scrape a specified file server location, reconcile the file data with the database,
    and maintain accurate records of file locations. It supports running the scraping task asynchronously via a background
    worker or synchronously for testing purposes.

    Args:
        None

    Form Data:
        scrape_location (str): The directory path on the file server to scrape.
        recursive (str): Indicates whether to recursively scrape subdirectories ('True' or 'False').

    Query Parameters:
        test (str, optional): If set to 'true', the scraping task runs synchronously for testing purposes.

    Headers:
        Content-Type (str): Should be 'application/x-www-form-urlencoded' or 'application/json'.
        Cookie (str): Session cookie for user authentication.
        Note: Request parameters can be sent either via form data, URL query parameters, or request headers.

    Returns:
        Response:
            - On GET request:
                - Renders 'scrape_location.html' template displaying the scraping form.
            - On POST request:
                - If 'test' parameter is 'true' and the user has admin role:
                    - Runs the scraping task synchronously and returns the results directly.
                - Else:
                    - Enqueues the scraping task to run in the background.
                    - Displays a flash message indicating that the scraping task has been initiated.
                    - Redirects to the home page.

    Usage:
        - **Accessing the Scraping Form:**
            - Navigate to the endpoint to view the scraping form.
        
        - **Initiating Scraping:**
            - Enter the desired 'Scrape Location' directory path.
            - Select whether to perform a recursive scrape.
            - Submit the form to start the scraping process.
        
        - **Testing Scraping Synchronously:**
            - Include the 'test=true' parameter in the URL or headers.
            - Submit the form to run the scraping task synchronously for testing.

    Raises:
        - Redirects with a flash message if:
            - The specified scrape location is invalid or does not exist.
            - An error occurs while initiating the scraping task.

    Examples:
        **Accessing the Scraping Form:**

            GET /scrape_location

        **Initiating Scraping with Form Data:**

            POST /scrape_location
            Form Data:
                scrape_location: "/archives/project2023"
                recursive: "True"

        **Initiating Test Scraping via Query Parameters:**

            POST /scrape_location?test=true
            Form Data:
                scrape_location: "/archives/project2023"
                recursive: "False"

        **Initiating Test Scraping via Headers:**

            POST /scrape_location
            Headers:
                Test: true
            Form Data:
                scrape_location: "/archives/project2023"
                recursive: "True"

    """
    # import task here to avoid circular import
    from archives_application.archiver.archiver_tasks import scrape_location_files_task
    
    try:
        # determine if the request is for testing the associated worker task
        # if the testing worker task, the task will be executed on this process and
        # not enqueued to be executed by the worker
        testing = is_test_request()

        # Check if this is an API request with user credentials
        request_is_authenticated = False
        form_request = True
        user_param = utils.FlaskAppUtils.retrieve_request_param('user', None)
        
        if user_param:
            form_request = False
            password_param = utils.FlaskAppUtils.retrieve_request_param('password')
            user = UserModel.query.filter_by(email=user_param).first()

            # Authenticate user with provided credentials
            if user and bcrypt.check_password_hash(user.password, password_param):
                request_is_authenticated = True
                
        elif current_user and current_user.is_authenticated:
            request_is_authenticated = True
            
        # If API request is not authenticated, return 401
        if not form_request and not request_is_authenticated:
            return flask.Response("Unauthorized", status=401)

        form = archiver_forms.ScrapeLocationForm()
        
        # Process form submission or API request
        if form.validate_on_submit() or (not form_request and request_is_authenticated):
            # Get parameters from form or request
            if form_request:
                scrape_target_path = form.target_path.data
                recursive = form.recursive.data
            else:
                scrape_target_path = utils.FlaskAppUtils.retrieve_request_param('scrape_location')
                recursive = utils.FlaskAppUtils.retrieve_request_param(
                    'recursive', default_value=True, param_is_bool=True
                )
                
                if not scrape_target_path:
                    return flask.Response("Missing required parameter: scrape_location", status=400)
            
            search_location = utils.FlaskAppUtils.user_path_to_app_path(path_from_user=scrape_target_path,
                                                                        app=flask.current_app)
            
            scrape_params = {'scrape_location': search_location,
                            'recursively': recursive,
                            'confirm_data': True}
            scrape_info = {'parameters': scrape_params}
            
            # if the request is for testing the worker task, we will execute the task on this process
            if testing:
                test_job_id = f"{scrape_location_files_task.__name__}_test_{datetime.now().strftime(r'%Y%m%d%H%M%S')}"
                new_task_record = WorkerTaskModel(task_id=test_job_id,
                                                time_enqueued=str(datetime.now()),
                                                origin='test',
                                                function_name=scrape_location_files_task.__name__,
                                                status= "queued")
                db.session.add(new_task_record)
                db.session.commit()
                
                scrape_params['queue_id'] = test_job_id
                scrape_results = scrape_location_files_task(**scrape_params)
                scrape_info['results'] = scrape_results
                scrape_info['task_id'] = test_job_id
                
                # Return JSON for API requests, redirect for form requests
                if not form_request:
                    return flask.jsonify(scrape_info)
                return flask.jsonify(scrape_info)
            
            # Enqueue the task for asynchronous processing
            nq_results = utils.RQTaskUtils.enqueue_new_task(db=db,
                                                            enqueued_function=scrape_location_files_task,
                                                            task_kwargs=scrape_params,
                                                            task_info=scrape_info,
                                                            timeout=3600)
            
            id = nq_results.get("_id")
            function_call = nq_results.get("description")
            
            # Return different responses for API vs. web form requests
            if not form_request:
                response_data = {
                    "message": "Scraping task successfully enqueued",
                    "task_id": id,
                    "function": function_call,
                    "parameters": utils.serializable_dict(scrape_params)
                }
                return flask.jsonify(response_data)
            
            # Web form response
            m = f"Scraping task has been successfully enqueued. Function Enqueued: {function_call}"
            flask.flash(m, 'success')
            testing_params = {} if not testing else {'test': str(bool(testing))}
            return flask.redirect(flask.url_for('archiver.scrape_location', values=testing_params))
        
        # If this is an API request but no parameters were provided, return an error
        if not form_request:
            return flask.Response("Missing required parameters", status=400)
            
        return flask.render_template('scrape_location.html', form=form)
    
    except Exception as e:
        if form_request:
            return utils.FlaskAppUtils.web_exception_subroutine(
                flash_message="Error scraping location: ",
                thrown_exception=e,
                app_obj=flask.current_app
            )
        else:
            return utils.FlaskAppUtils.api_exception_subroutine(
                response_message="Error scraping location: ",
                thrown_exception=e
            )
