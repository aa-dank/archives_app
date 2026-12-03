# archives_application/archiver/server_edit.py

import errno
import math
import flask
import flask_sqlalchemy
import os
import shutil
from sqlalchemy import func, select
from typing import List, Callable
from archives_application import create_app, utils
from archives_application.archiver import archiver_tasks
from archives_application.models import FileLocationModel, FileModel
# Create the app context so that tasks can access app extensions even though
# they are not running in the main thread.
app = create_app()


def directory_contents_quantities(dir_path: str, server_location: str, db: flask_sqlalchemy.SQLAlchemy):
    """Count indexed files and bytes in an archive directory subtree.

    Args:
        dir_path: App-visible directory whose contents are being estimated.
        server_location: App-visible archive root for relative conversion.
        db: SQLAlchemy extension used for the aggregate query.

    Returns:
        A (file_count, total_bytes) tuple of integers, using zero for an
        empty aggregate. Counts describe indexed locations, not a live scan.

    Raises:
        ValueError: Directory conversion fails or escapes the archive root.
        sqlalchemy.exc.SQLAlchemyError: The aggregate query fails.

    Notes:
        Requires an app context; does not commit. Case-insensitive directory
        boundaries and literal wildcard escaping match reconciliation, so
        operation limits are estimated against the same indexed scope.
    """
    dir_query_str = utils.FileServerUtils.app_path_to_db_dir(dir_path, server_location)[0]
    file_location_entries = db.session.query(FileLocationModel) \
        .filter(FileLocationModel.directory_filter(dir_query_str)) \
        .join(FileModel, FileLocationModel.file_id == FileModel.id) \
        .with_entities(func.count(FileLocationModel.id).label('count'), func.sum(FileModel.size).label('total_size')) \
        .one()

    files_effected = file_location_entries.count
    data_effected = int(file_location_entries.total_size) if file_location_entries.total_size else 0
    return files_effected, data_effected


class ServerEditPathNotFoundError(FileNotFoundError):
    """The source path for a server edit is absent from the file server."""

    def __init__(self, entered_path: str, app_path: str):
        self.entered_path = entered_path
        super().__init__(f"Path to asset does not exist: {app_path}\nEntered path: {entered_path}")


class ServerEdit:
    """
    This class is used to create a server edit object, which represents a change to the file server.
    The change can be of the following types: DELETE, RENAME, MOVE, CREATE.
    """
    
    def __init__(self, server_location, change_type, exclusion_functions: List[Callable[[str], bool]] = [], new_path: str=None, old_path: str=None):
        """Prepare and validate a server edit without performing the edit.

        Args:
            server_location: App-visible archive root used for operation limits.
            change_type: DELETE, RENAME, MOVE, or CREATE, ignoring letter case.
            exclusion_functions: File-path predicates that return true when a
                discovered file should be excluded from indexing.
            new_path: Optional user-facing destination; MOVE supplies a parent
                directory, while RENAME supplies the final new asset path.
            old_path: Optional user-facing source file/directory path.

        Raises:
            ServerEditPathNotFoundError: A supplied source does not exist.
            Exception: Path conversion fails, the archive root is selected as
                source, or rename parent/destination validation fails.

        Notes:
            Requires the Flask app context. Converts user paths to app paths,
            reads source filesystem state, and initializes audit/quantity fields.
            Rename validation uses database case rules and permits an existing
            destination only when it identifies the same filesystem object.
            Filesystem mutation and reconciliation enqueueing happen in execute().
        """
        self.server_location = server_location
        self.change_type = change_type
        self.exclusion_functions = exclusion_functions
        self.new_path = None
        if new_path:
            self.new_path = utils.FlaskAppUtils.user_path_to_app_path(path_from_user=new_path,
                                                                      app=flask.current_app)

        self.old_path = None
        if old_path:
            self.old_path = utils.FlaskAppUtils.user_path_to_app_path(path_from_user=old_path,
                                                                      app=flask.current_app)
            if not os.path.exists(self.old_path):
                raise ServerEditPathNotFoundError(old_path, self.old_path)

            if self.old_path == server_location:
                raise Exception(f"Server root directory chosen\nold_path: {self.old_path}\nserver_location: {server_location}")
        self.change_executed = False
        self.data_effected = 0
        
        # if the ServerEdit is a move, change, or edit, determine if the change is to a file or directory
        self.is_file = False
        if self.old_path:
            self.is_file = os.path.isfile(self.old_path)
        self.files_effected = 1 if self.is_file else 0

        # if ServerEdit is a RENAME edit...
        if self.change_type.upper() == 'RENAME':
            # ...make sure that the old and new paths have the same parent directory
            old_parent_dir = os.path.dirname(self.old_path)
            new_parent_dir = os.path.dirname(self.new_path)
            same_parent = flask.current_app.extensions['sqlalchemy'].session.scalar(
                select(func.lower(old_parent_dir) == func.lower(new_parent_dir)))
            if not same_parent:
                raise Exception(f"Attempt at renaming paths failed. Parent directories are not the same: \n {self.new_path}\n{self.old_path}")
            
            # ...determine if new path already exists
            if os.path.exists(self.new_path) and not self._rename_targets_source():
                raise Exception(f"Cannot rename to a path that already exists: {self.new_path}")

    def to_dict(self):
        """
        Returns a dictionary representation of the ServerEdit object.
        """
        return {'server_location': self.server_location,
                'change_type': self.change_type,
                'new_path': self.new_path,
                'old_path': self.old_path,
                'change_executed': self.change_executed,
                'is_file': self.is_file,
                'data_effected': self.data_effected,
                'files_effected': self.files_effected}

    def _check_against_limits(self, files_limit, effected_data_limit):
        """
        Checks if the number of files and the amount of data affected by the change is within the limits set by the files_limit and effected_data_limit parameters.
        If either of these limits is breached, an exception is raised.
        """
        if effected_data_limit and self.data_effected and self.data_effected > effected_data_limit:
            raise Exception(
                f"ServerEdit data limit breached. Too much data effected by change type '{self.change_type}'.\nOld path: {self.old_path}\nNew path: {self.new_path}")

        if files_limit and self.files_effected and self.files_effected > files_limit:
            raise Exception(
                f"ServerEdit file limit breached. Too many files effected by change type '{self.change_type}.'\nOld path: {self.old_path}\nNew path: {self.new_path}")
    
    @staticmethod
    def _add_int_to_filename(filename: str, int_to_add: int):
        """
        Adds an integer to the filename before the file extension.
        :param filename: str: The filename to which the integer is to be added.
        :param int_to_add: int: The integer to add to the filename.
        """
        unique_suffix = f"_({int_to_add})"
        filename_parts = filename.split('.')
        if len(filename_parts) == 1:
            return filename + unique_suffix
        
        return '.'.join(filename_parts[:-1]) + unique_suffix + '.' + filename_parts[-1]

    @staticmethod
    def estimate_timeout_seconds(change_type: str, is_file: bool, files_effected: int,
                                timeout_floor: int = 1200, timeout_ceiling: int = 14400):
        """
        Derive a task timeout from the estimated amount of work in the edit.

        Single-file edits keep a short timeout floor. Directory edits scale upward
        with the number of rows/files affected, bounded by a ceiling to prevent
        unbounded timeouts while still allowing large reconciliations to finish.
        """
        files_effected = max(0, int(files_effected or 0))
        change_type = (change_type or '').upper()

        if is_file or not files_effected or change_type in {'CREATE'}:
            return timeout_floor

        # Directory-level renames/moves reconcile every affected file row, so scale
        # the timeout to the amount of work rather than a fixed 1200s value.
        derived_timeout = timeout_floor + int(math.ceil(files_effected * 0.2))
        return max(timeout_floor, min(derived_timeout, timeout_ceiling))

    def execute(self, files_limit = 500, effected_data_limit=500000000, timeout=None):
        """Perform the prepared filesystem edit and enqueue database reconciliation.

        Args:
            files_limit: Maximum indexed file count for bounded operations;
                None disables this limit.
            effected_data_limit: Maximum affected bytes; None disables the limit.
            timeout: Explicit reconciliation timeout in seconds. None uses the
                existing estimate based on operation type and affected quantity.

        Returns:
            A result dictionary including change_executed and, when applicable,
            reconciliation job metadata. Successful CREATE and no-op RENAME
            operations need no reconciliation job. This method does not return
            a success Boolean or wait for queued reconciliation to finish.

        Raises:
            Exception: Operation limits, collisions, path rules, permissions,
                filesystem changes, or enqueueing fail. Rename/move failures
                are wrapped with their operation-specific diagnostic messages.

        Notes:
            Requires an app context and a validated ServerEdit. Physical changes
            precede asynchronous database reconciliation. Directory operations
            check quantities first. Case-only renames may address the source
            itself; other existing rename destinations are rejected. New moves
            retain their actual destination for the queued reconciliation job.
        """

        def on_rmtree_error(func, path, exc_info):
            """
            This function is called by the shutil.rmtree function if it encounters an error while removing a directory.
            Attempts to change the permissions of the file or directory and try again. If the error persists, an exception is raised, 
            but more informative error message is given.
            :param func: The function that raised the exception.
            :param path: The path to the file or directory that caused the exception.
            :param exc_info: The exception information.
            """
            # If the exception is a permission error, change the permissions of the file or directory and try again.
            if not os.access(path, os.W_OK):
                os.chmod(path, 0o700)
                func(path)
            
            else:
                raise Exception(f"Error removing path: {path} - {exc_info[1]}")

        def enqueue_change_task(task_func):
            """
            Enqueues a new task to execute the specified task function.
            :param task_func: The task function to be executed.
            :return: Dictionary containing the results of the enqueuing task.
            :rtype: dict
            """
            task_info = utils.serializable_dict(self.to_dict())
            effective_timeout = timeout
            if effective_timeout is None:
                effective_timeout = self.estimate_timeout_seconds(
                    change_type=self.change_type,
                    is_file=self.is_file,
                    files_effected=self.files_effected,
                )
            return utils.RQTaskUtils.enqueue_new_task(db=flask.current_app.extensions['sqlalchemy'],
                                                      enqueued_function=task_func,
                                                      timeout=effective_timeout,
                                                      task_info=task_info)
        
        
        # If the change type is 'DELETE'
        if self.change_type.upper() == 'DELETE':
            enqueueing_results = {}
            
            # if the deleted asset is a file, we need to get the size of the file before removing
            if self.is_file:
                self.data_effected = os.path.getsize(self.old_path)
                os.remove(self.old_path)
                self.change_executed = True
                self.files_effected = 1
                enqueueing_results = enqueue_change_task(self.add_deletion_to_db_task)
                enqueueing_results['change_executed'] = self.change_executed
                return enqueueing_results

            # if the deleted asset is a dir we need to add up all the files and their sizes before removing
            self._get_quantity_effected(dir_path=self.old_path,
                                        db=flask.current_app.extensions['sqlalchemy'])

            # make sure change is not in excess of limits set
            self._check_against_limits(files_limit, effected_data_limit)

            # remove directory and contents
            shutil.rmtree(self.old_path, onerror=on_rmtree_error)
            self.change_executed = True
            enqueueing_results = enqueue_change_task(self.add_deletion_to_db_task)
            enqueueing_results['change_executed'] = self.change_executed
            return enqueueing_results

        # If the change type is 'RENAME'
        if self.change_type.upper() == 'RENAME':
            enqueueing_results = {}
            old_path = self.old_path
            old_path_list = utils.FileServerUtils.split_path(old_path)
            new_path_list = utils.FileServerUtils.split_path(self.new_path)
            if not len(old_path_list) == len(new_path_list):
                raise Exception(
                    f"Attempt at renaming paths failed. Parent directories are not the same: \n {self.new_path}\n{self.old_path}")

            # if this a change of a filepath, we need to cleanse the filename
            if self.is_file:
                self.files_effected = 1
                self.data_effected = os.path.getsize(old_path) #bytes
                new_path_list[-1] = utils.FilesUtils.cleanse_filename(new_path_list[-1])

            else:
                self._get_quantity_effected(dir_path=self.old_path,
                                            db=flask.current_app.extensions['sqlalchemy'])

            # make sure change is not in excess of limits set
            self._check_against_limits(files_limit, effected_data_limit)
            if old_path == self.new_path:            
                self.change_executed = True
                self.files_effected = 0
                self.data_effected = 0
                return {'change_executed': self.change_executed}
                
            try:
                # if the new path already exists, throw an exception
                if os.path.exists(self.new_path) and not self._rename_targets_source():
                    raise Exception(f"Cannot rename to a path that already exists: {self.new_path}")
                
                os.rename(self.old_path, self.new_path)
                self.change_executed = True
                enqueueing_results = enqueue_change_task(self.add_renaming_to_db_task)
                enqueueing_results['change_executed'] = self.change_executed
            except OSError as e:
                e_msg = ""
                if e.errno == errno.ENOTEMPTY:
                    e_msg = "Cannot rename a directory that is not empty: {self.old_path}"
                elif e.errno == errno.EACCES:
                    e_msg = "Cannot rename a directory that is not empty: {self.old_path}. It might be in use by another process."
                elif e.errno == errno.ENOTDIR:
                    e_msg = f"Cannot rename a file that is not a directory: {self.old_path}. It might be in use by another process."
                else:
                    e_msg = f"Cannot rename the file or directory: {self.old_path}. It might be in use by another process."
                e_msg += f"\n{e}"

                raise Exception(e_msg)
            except Exception as e:
                raise Exception(f"Exception trying to rename the file or directory:\n{e}")

            return enqueueing_results

        # if the change_type is 'MOVE'
        if self.change_type.upper() == 'MOVE':
            try:
                if self.is_file:
                    filename = utils.FileServerUtils.split_path(self.old_path)[-1]
                    destination_path = os.path.join(self.new_path, filename)
                    
                    # if the file already exists in the destination directory, add a unique suffix to the filename
                    unique_filename_suffix_int = 0
                    while os.path.exists(destination_path):
                        unique_filename_suffix_int += 1
                        new_filename = self._add_int_to_filename(filename, unique_filename_suffix_int)
                        destination_path = os.path.join(self.new_path, new_filename)
                    
                    self.new_path = destination_path
                    self.data_effected = os.path.getsize(self.old_path)
                    self._check_against_limits(files_limit, effected_data_limit)
                    shutil.copyfile(src=self.old_path, dst=destination_path)
                    os.remove(self.old_path)
                    self.change_executed = True
                
                else:
                    # make sure change is not in excess of limits set
                    self._get_quantity_effected(dir_path=self.old_path,
                                                db=flask.current_app.extensions['sqlalchemy'])
                    self._check_against_limits(files_limit, effected_data_limit)

                    # cannot move a directory within itself
                    old_path, new_path = flask.current_app.extensions['sqlalchemy'].session.execute(
                        select(func.lower(self.old_path), func.lower(self.new_path))).one()
                    # Require a component boundary: A2 is not a child of A.
                    if new_path == old_path or new_path.startswith(old_path.rstrip(os.sep) + os.sep):
                        raise Exception(
                            f"Cannot move a directory within itself.\nOld path: {self.old_path}\nNew path: {self.new_path}")

                    # if the directory already exists in the destination directory, add a unique suffix to the directory name
                    base_dir_name = os.path.basename(self.old_path)
                    unique_new_path = os.path.join(self.new_path, base_dir_name)
                    unique_suffix_int = 0
                    while os.path.exists(unique_new_path):
                        unique_suffix_int += 1
                        unique_new_path = os.path.join(self.new_path, base_dir_name + f"_({unique_suffix_int})")
                        self.new_path = unique_new_path

                    # move directory and contents
                    shutil.move(self.old_path, unique_new_path, copy_function=shutil.copytree)
                    # Retain the actual destination for the queued reconciliation,
                    # including collision suffixes. Older jobs store only the parent.
                    self._moved_directory_path = unique_new_path
                    self.change_executed = True
              
                enqueueing_results = enqueue_change_task(self.add_move_to_db_task)
                enqueueing_results['change_executed'] = self.change_executed
                return enqueueing_results
            
            except Exception as e:
                if type(e) == shutil.Error:
                    e_str = f"Exception trying to move the directory. Is there a collision with an existing file/directory? If it is permissions issue, consider that it might be someone using a directory that would be changed \n{e}"
                    raise Exception(e_str)
                raise Exception(f"Exception trying to move the directory:\n{e}")

        # if the change_type is 'CREATE'
        if self.change_type.upper() == 'CREATE':
            if not os.path.exists(self.new_path):
                os.makedirs(self.new_path)
            self.change_executed = True
            self.files_effected = 0
            self.data_effected = 0
            return {'change_executed': self.change_executed}

        results = {'change_executed': self.change_executed}
        return results

    def _get_quantity_effected(self, dir_path, db):
        """
        Sends a query to the database to get the number of files and the amount of data that will be effected in
        a given directory.
        :param dir_path: path to the directory
        :param db: SQLAlchemy database object (flask.current_app.extensions['sqlalchemy'])
        """
        self.files_effected, self.data_effected = directory_contents_quantities(dir_path=dir_path,
                                                                               server_location=self.server_location,
                                                                               db=db)
        return self.files_effected, self.data_effected

    def add_deletion_to_db_task(self, queue_id):
        """Reconcile a completed physical deletion against indexed locations.

        Args:
            queue_id: Existing WorkerTaskModel task ID for this deletion job.

        Returns:
            Task details containing the source path, task ID, and committed
            location_entries_effected/files_entries_effected counters.

        Raises:
            Exception: Selection, cleanup, commit, or progress persistence fails;
                pending work is rolled back and failed task status is recorded.

        Notes:
            Enters the worker app context. Selects the exact normalized file or
            boundary-safe directory subtree, including any legacy duplicate
            matches. Each location removal and retention-aware parent cleanup
            commits together; earlier completed removals survive a later failure.
            Performs no filesystem deletion itself.
        """
        with app.app_context():
            db = flask.current_app.extensions['sqlalchemy']
            utils.RQTaskUtils.initiate_task_subroutine(q_id=queue_id, sql_db=db)
            deletion_log = {
                'task_id': queue_id,
                'location_entries_effected': 0,
                'files_entries_effected': 0,
                'old_path': self.old_path,
            }

            try:
                archive_root = flask.current_app.config['ARCHIVES_LOCATION']
                locations = db.session.query(FileLocationModel)
                if self.is_file:
                    directory, filename = utils.FileServerUtils.app_path_to_db_location(self.old_path, archive_root)
                    locations = locations.filter(FileLocationModel.path_filter(directory, filename))
                else:
                    directory = utils.FileServerUtils.app_path_to_db_dir(self.old_path, archive_root)[0]
                    locations = locations.filter(FileLocationModel.directory_filter(directory))

                # More than one indexed row can refer to a deleted path. Apply
                # the same cleanup to every match, for files and directories.
                for location in locations.all():
                    outcome = location.remove_from_db()
                    db.session.commit()
                    deletion_log['location_entries_effected'] += int(outcome["location_removed"])
                    deletion_log['files_entries_effected'] += int(outcome["file_removed"])
            except Exception:
                db.session.rollback()
                utils.RQTaskUtils.failed_task_subroutine(q_id=queue_id, sql_db=db, task_result=deletion_log)
                raise

            utils.RQTaskUtils.complete_task_subroutine(q_id=queue_id, sql_db=db, task_result=deletion_log)
            return deletion_log
    

    def _rename_targets_source(self):
        """Check whether an existing rename destination is the source itself.

        Returns:
            True when the two paths compare equal under database lower() and
            os.path.samefile() identifies the same filesystem object; otherwise
            false. This check permits capitalization-only rename targets.

        Raises:
            OSError: Source/destination metadata cannot be read.
            sqlalchemy.exc.SQLAlchemyError: The case comparison query fails.

        Notes:
            Requires the caller's app context and existing old_path/new_path.
            This reads filesystem metadata but performs no mutation or commit.
        """
        db = flask.current_app.extensions['sqlalchemy']
        same_path = db.session.scalar(select(func.lower(self.old_path) == func.lower(self.new_path)))
        return same_path and os.path.samefile(self.old_path, self.new_path)

    def add_renaming_to_db_task(self, queue_id):
        """Reconcile this completed rename using the shared relocation workflow.

        Args:
            queue_id: Existing WorkerTaskModel task ID for the rename job.

        Returns:
            Relocation task details and committed location/file counters.

        Raises:
            Exception: Reconciliation fails; the shared workflow rolls back
                pending work, records failed status, and propagates the error.

        Notes:
            Delegates app-context and transaction handling to
            _reconcile_relocation(). No filesystem rename is performed here.
        """
        return self._reconcile_relocation(queue_id, moving=False)

    def add_move_to_db_task(self, queue_id):
        """Reconcile this completed move using the shared relocation workflow.

        Args:
            queue_id: Existing WorkerTaskModel task ID for the move job.

        Returns:
            Relocation task details and committed location/file counters.

        Raises:
            Exception: Reconciliation fails; pending work is rolled back,
                failed status is recorded, and the error propagates.

        Notes:
            Delegates app-context/transaction handling to _reconcile_relocation().
            Missing source index rows can trigger verified fallback indexing;
            moved directories can enqueue indexing for undiscovered files.
        """
        return self._reconcile_relocation(queue_id, moving=True)

    def _reconcile_relocation(self, queue_id, *, moving):
        """Update indexed locations after a physical rename or move.

        Args:
            queue_id: Existing WorkerTaskModel task ID for status reporting.
            moving: True for MOVE, enabling missing-path cleanup, verified
                fallback indexing, and discovery of unindexed destination files.
                False handles RENAME without a destination filesystem walk.

        Returns:
            Task ID, source/destination paths, is_file, and committed
            location_entries_effected/files_entries_effected counters.

        Raises:
            ValueError: A relative path or location component is invalid.
            FileNotFoundError: A file needed for move fallback indexing is absent.
            Exception: Database work, filesystem inspection, hashing, or queue
                operations fail; pending work is rolled back, failed task status
                is recorded, and the exception propagates without automatic retry.

        Notes:
            Enters the worker app context. Location changes and any displaced
            content cleanup commit together per file. Case-only changes retain
            source IDs and hash timestamps. Older queued directory moves may
            store a parent destination; newer jobs carry the exact final path.
            Existing exclusions apply to fallback/discovery. Earlier commits
            remain durable if a later location or child enqueue fails.
        """
        with app.app_context():
            db = flask.current_app.extensions['sqlalchemy']
            log = {'task_id': queue_id, 'old_path': self.old_path, 'new_path': self.new_path,
                   'is_file': self.is_file, 'location_entries_effected': 0, 'files_entries_effected': 0}
            utils.RQTaskUtils.initiate_task_subroutine(q_id=queue_id, sql_db=db)
            try:
                archive_root = flask.current_app.config['ARCHIVES_LOCATION']
                if self.is_file:
                    old_directory, old_filename = utils.FileServerUtils.app_path_to_db_location(self.old_path, archive_root)
                    directory, filename = utils.FileServerUtils.app_path_to_db_location(self.new_path, archive_root)
                    source = db.session.query(FileLocationModel).filter(
                        FileLocationModel.path_filter(old_directory, old_filename)).first()
                    if source is not None:
                        changes = source.relocate_to(directory, filename)
                        db.session.commit()
                        for key, increment in changes.items():
                            log[key] += increment
                    elif moving and not any(exclude(self.new_path) for exclude in self.exclusion_functions):
                        if not os.path.isfile(self.new_path):
                            raise FileNotFoundError(f'File does not exist at new path: {self.new_path}')
                        result = FileLocationModel.record_verified(
                            directory, filename, utils.FilesUtils.get_hash(self.new_path),
                            os.path.getsize(self.new_path), cleanup_displaced=True)
                        db.session.commit()
                        log['location_entries_effected'] += 1
                        log['files_entries_effected'] += result['Files Added']
                else:
                    old_directory = utils.FileServerUtils.app_path_to_db_dir(self.old_path, archive_root)[0]
                    # New jobs retain the exact moved directory. Historical jobs
                    # carry its destination parent (or a suffixed destination).
                    destination = self.new_path
                    if moving:
                        if hasattr(self, '_moved_directory_path'):
                            destination = self._moved_directory_path
                        elif not os.path.basename(destination).startswith(os.path.basename(self.old_path) + '_('):
                            # Older ordinary jobs stored the destination parent;
                            # older collision jobs stored the final suffixed name.
                            destination = os.path.join(destination, os.path.basename(self.old_path))
                    new_directory = utils.FileServerUtils.app_path_to_db_dir(destination, archive_root)[0]
                    old_depth = len(old_directory.split('/')) if old_directory else 0
                    # Scalar snapshots remain usable across each location's commit.
                    snapshots = db.session.query(
                        FileLocationModel.id, FileLocationModel.file_server_directories,
                        FileLocationModel.filename,
                    ).filter(FileLocationModel.directory_filter(old_directory)).all()
                    for snapshot in snapshots:
                        source = db.session.get(FileLocationModel, snapshot.id)
                        if source is None:
                            continue
                        # Replace only the old prefix: A/B/child -> X/Y/child.
                        stored_directory = FileLocationModel.normalize_directory(snapshot.file_server_directories)
                        suffix = stored_directory.split('/')[old_depth:]
                        directory = '/'.join([part for part in [new_directory, *suffix] if part])
                        actual_path = os.path.join(archive_root, directory, snapshot.filename)
                        if moving and not os.path.exists(actual_path):
                            outcome = source.remove_from_db()
                            changes = {'location_entries_effected': int(outcome['location_removed']),
                                       'files_entries_effected': int(outcome['file_removed'])}
                        else:
                            changes = source.relocate_to(directory, snapshot.filename)
                        db.session.commit()
                        for key, increment in changes.items():
                            log[key] += increment
                    if moving:
                        for root, _, files in os.walk(destination):
                            directory = utils.FileServerUtils.app_path_to_db_dir(root, archive_root)[0]
                            for filename in files:
                                path = os.path.join(root, filename)
                                if any(exclude(path) for exclude in self.exclusion_functions):
                                    continue
                                indexed = db.session.query(FileLocationModel.id).filter(
                                    FileLocationModel.path_filter(directory, filename)).first()
                                if indexed is None:
                                    utils.RQTaskUtils.enqueue_new_task(
                                        db=db, enqueued_function=archiver_tasks.add_file_to_db_task,
                                        task_kwargs={'filepath': path})
            except Exception:
                db.session.rollback()
                utils.RQTaskUtils.failed_task_subroutine(q_id=queue_id, sql_db=db, task_result=log)
                raise
            utils.RQTaskUtils.complete_task_subroutine(q_id=queue_id, sql_db=db, task_result=log)
            return log
