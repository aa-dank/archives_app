# archives_application/utils.py

import fitz
import flask
import flask_sqlalchemy
import hashlib
import os
import pandas as pd
import psutil
import random
import re
import redis
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from flask_login import current_user
from functools import wraps
from pathlib import Path, PureWindowsPath
from PIL import Image
from sqlalchemy import select
from sqlalchemy.sql.expression import func
from typing import Union, List, Dict

from archives_application.models import WorkerTaskModel, UserModel, FileLocationModel


class RequestParameterValidationError(ValueError):
    """Raised when a request parameter cannot be parsed as its requested type."""


def spreadsheet_download_name(stem: str) -> str:
    """Name an XLSX download using its report stem and the current UTC time."""
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stem}_{timestamp}.xlsx"


def contains_unicode(text):
    """
    Determine whether the provided text contains any non-ASCII (i.e., outside the 0x00–0x7F range) characters.

    A character is considered "Unicode" for the purpose of this function if it is not representable
    in standard 7‑bit ASCII. This is often useful when normalizing filenames, validating user input
    destined for legacy systems, or deciding whether additional encoding/cleansing steps are required.

    Args:
        text (str): The input string to inspect. If None or not a string, False is returned.

    Returns:
        bool: True if at least one non-ASCII character is present; False otherwise.

    Examples:
        >>> contains_unicode("Project_123")
        False
        >>> contains_unicode("Café")
        True
        >>> contains_unicode("Δvalue")
        True
        >>> contains_unicode("")
        False

    Notes:
        - The implementation uses a regex matching any character outside the ASCII range.
        - This does not validate encoding; it only inspects code points in the Python string.
    """
    pattern = re.compile(r'[^\x00-\x7F]+')
    return bool(pattern.search(text))

def sanitize_unicode(text, replacement=''):
    """
    Replace non-ASCII (Unicode) characters in a string with a replacement value.

    This utility is intended for contexts (filenames, legacy systems, logs) that
    require strict 7-bit ASCII. Any character outside the range 0x00–0x7F is removed
    or substituted.

    Args:
        text (str): Input string to cleanse. If None, an empty string is returned.
        replacement (str): String to insert in place of each non-ASCII character.
                           Defaults to '' (removal).

    Returns:
        str: The cleansed string containing only ASCII characters plus any replacements.

    Examples:
        >>> sanitize_unicode("Café")
        'Caf'
        >>> sanitize_unicode("Café", replacement='?')
        'Caf?'
        >>> sanitize_unicode("Δ-value-№42")
        '-value-42'

    Notes:
        - Does not normalize composed/decomposed Unicode; it only strips bytes outside ASCII.
        - Use unicodedata.normalize() beforehand if canonical form matters.
        - Safe for filenames, but further filtering of reserved characters may still be required.
    """
    pattern = re.compile(r'[^\x00-\x7F]+')
    cleaned_text = pattern.sub(replacement, text)

    return cleaned_text

def is_valid_email(potential_email: str):
    """
    Validates an email address using a regular expression.
    :param potential_email: The email address to validate.
    :return: A re.Match object if the email is valid, None otherwise.
    """
    email_regex = r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b'
    return re.fullmatch(email_regex, potential_email)

def serializable_dict(some_dict: dict):
    """
    Convert a dictionary's values to JSON-serializable (string) representations.

    Datetime objects are formatted as 'YYYY-MM-DD HH:MM:SS'. All other values are
    coerced to str() to ensure compatibility with JSON encoders that expect only
    primitive types.

    Args:
        some_dict (dict): Input dictionary with arbitrary value types.

    Returns:
        dict: New dictionary with same keys; values converted to strings
              (datetimes formatted explicitly).

    Examples:
        >>> from datetime import datetime
        >>> serializable_dict({'id': 7, 'when': datetime(2023, 9, 1, 14, 30), 'ok': True})
        {'id': '7', 'when': '2023-09-01 14:30:00', 'ok': 'True'}

    Caveats:
        - Type information is lost after coercion (e.g., ints, bools, None become strings).
        - If downstream consumers rely on original types, keep the original dict.
        - For timezone-aware datetimes, no conversion to UTC is performed; they are
          stringified as-is after .strftime() (which drops tz info). Normalize first
          if needed.

    Alternatives:
        - For richer typing preservation, implement a custom JSONEncoder instead of
          coercing everything here.
    """
    serial_dict = {k: v.strftime('%Y-%m-%d %H:%M:%S') if isinstance(v, datetime) else str(v) for k, v in some_dict.items()}
    return serial_dict

def html_table_from_df(df, path_columns: List[str] = [], html_columns: List[str] = [], space_holder: str = '1spc_hldr1', column_widths: Dict[str, str] = {}):
    """
    Turns a pandas dataframe into a formatted html table, ready for flask.render_template(). 
    This function replaces spaces in dataframe values with the space_holder which is returned with the html table for use 
    in replacement of the space_holder with the html space character, '&nbsp;'. (eg replace(space_holder, '&nbsp;')
    :param df: pandas dataframe
    :param path_columns: list of column names that contain file paths
    :param space_holder: string to replace spaces in file paths with
    :param column_widths: dictionary of column names and their corresponding widths
    :param html_columns: list of column names that need to be transformed to render correctly in HTML
    :return: html table string
    """
    df = df.copy()

    # The following lines of code are to resolve an issue where html collapses multiple spaces into one space but 
    # to_html() escapes the non-collapsing html space character. The solution is to replace spaces in filepaths with 
    # a uncommon char sequence before the to_html() render and then replace the char sequence with the non-collapsing
    # html space character after the to_html() render.
    for col_name in path_columns:
        html_spaces = lambda pth: pth.replace(' ', space_holder) if isinstance(pth, str) else pth
        df[col_name] = df[col_name].apply(html_spaces)

        # replace empty values with "UNKNOWN"
        df[col_name] = df[col_name].apply(lambda pth: "UNKNOWN" if (pth == '' or pd.isnull(pth) or type(pth) == type(None)) else pth)
    
    # Replace newlines with <br> in the specified HTML columns
    for col_name in html_columns:
        if col_name in df.columns:
            df[col_name] = df[col_name].apply(lambda x: x.replace('\n', '<br>') if isinstance(x, str) else x)

    df_html = df.to_html(classes='table-dark table-striped table-bordered table-hover table-sm',
                         index=False,
                         justify='left',
                         render_links=True,
                         escape= not html_columns) # escape=False to allow html in the columns

    # These lines add some css to the html table to format it to sit neatly within the div container.
    df_html = df_html.replace('<table', '<table style="table-layout: auto; width: 100%;"')
    df_html = df_html.replace('<td', '<td style="word-break: break-word;"')

    # Adjust column widths based on the given column_widths dictionary
    for column, width in column_widths.items():
        df_html = df_html.replace(f'<th>{column}</th>', f'<th style="width: {width};">{column}</th>')

    df_html = df_html.replace(space_holder, '&nbsp;')
    return df_html


class FileServerUtils:
    """
    To provide additional context for utility functions, they are organized as static methods under classes.
    This class is for utility functions that are specific to the file server.
    """

    @staticmethod
    def split_path(path):
        """
        Split a path into a list of directories/files/mount points. It is built to accomodate Splitting both Windows and Linux paths
        on linux systems. (It will not necessarily work to process linux paths on Windows systems)
        :param path: The path to split.
        """

        def detect_filepath_type(filepath):
            """
            Detects the cooresponding OS of the filepath. (Windows, Linux, or Unknown)
            :param filepath: The filepath to detect.
            :return: The OS of the filepath. (Windows, Linux, or Unknown)
            """
            windows_pattern = r"^[A-Za-z]:\\(.+)$"
            linux_pattern = r"^/([^/]+/)*[^/]+$"

            if re.match(windows_pattern, filepath):
                return "Windows"
            elif re.match(linux_pattern, filepath):
                return "Linux"
            else:
                return "Unknown"
            
        def split_windows_path(filepath):
            """
            Splits a windows filepath into its components.
            """
            parts = []
            curr_part = ""
            is_absolute = False

            if filepath.startswith("\\\\"):
                # UNC path
                parts.append(filepath[:2])
                filepath = filepath[2:]
            elif len(filepath) >= 2 and filepath[1] == ":":
                # Absolute path
                parts.append(filepath[:2])
                filepath = filepath[2:]
                is_absolute = True

            for char in filepath:
                if char == "\\":
                    if curr_part:
                        parts.append(curr_part)
                        curr_part = ""
                else:
                    curr_part += char

            if curr_part:
                parts.append(curr_part)

            if not is_absolute and not parts:
                # Relative path with a single directory or filename
                parts.append(curr_part)

            return parts
        
        def split_other_path(path):

            allparts = []
            while True:
                parts = os.path.split(path)
                if parts[0] == path:  # sentinel for absolute paths
                    allparts.insert(0, parts[0]) 
                    break
                elif parts[1] == path:  # sentinel for relative paths
                    allparts.insert(0, parts[1])
                    break
                else:
                    path = parts[0]
                    allparts.insert(0, parts[1])
            return allparts

        path = str(path)
        path_type = detect_filepath_type(path)
        
        if path_type == "Windows":
            return split_windows_path(path)
        
        return split_other_path(path)

    @staticmethod
    def _clean_split_parts(path_parts):
        """Remove empty/root-only markers from split path parts."""
        return [part for part in path_parts if part not in ['/', '//', '', '///', '////']]

    @staticmethod
    def _is_absolute_path(path_value):
        """Return True when the value looks like an absolute Windows/UNC or Linux path."""
        path_str = str(path_value)
        return path_str.startswith("\\\\") or path_str.startswith('/') or (len(path_str) >= 2 and path_str[1] == ':')

    @staticmethod
    def _relative_archive_path_parts(path_value, archives_location):
        """
        Return archive-root-relative path parts when the value can be interpreted that way.

        Returns None for absolute paths that do not live under archives_location.
        """
        if path_value is None:
            return None

        path_str = str(path_value).strip()
        if not path_str:
            return []

        archive_root_parts = FileServerUtils.split_path(str(archives_location))
        path_parts = FileServerUtils.split_path(path_str)

        if path_parts[:len(archive_root_parts)] == archive_root_parts:
            return FileServerUtils._clean_split_parts(path_parts[len(archive_root_parts):])

        if FileServerUtils._is_absolute_path(path_str):
            return None

        return FileServerUtils._clean_split_parts(path_parts)

    @staticmethod
    def relative_archive_path_to_user_path(relative_path, user_archives_location, user_location_networked = False, filename = None):
        """
        Join an archive-root-relative path to the user-facing archive mount point using
        Windows backslash separators. Core primitive called by ``user_path_from_db_data``,
        ``archived_file_path_to_user_path``, and ``app_path_to_user_path``.

        :param relative_path: Archive-root-relative directory path, e.g. ``"ClientFiles/ProjectX"``.
        :param user_archives_location: User-facing mount point or UNC root, e.g.
            ``"\\\\fileserver\\Archives"`` or ``"Z:\\Archives"``.
        :param user_location_networked: Force a ``\\\\`` UNC prefix on the result. Defaults to False.
        :param filename: Optional filename to append (e.g. ``files.filename``). Defaults to None.
        :return: Windows-style path, e.g. ``"\\\\fileserver\\Archives\\ClientFiles\\ProjectX\\report.pdf"``.
        """
        relative_parts = FileServerUtils._clean_split_parts(FileServerUtils.split_path(relative_path))
        user_root_parts = FileServerUtils._clean_split_parts(FileServerUtils.split_path(user_archives_location))
        user_file_path_list = user_root_parts + relative_parts
        if filename:
            user_file_path_list.append(filename)

        user_file_path = "\\".join(user_file_path_list)
        user_file_path = user_file_path.lstrip('\\')
        if user_location_networked:
            while not user_file_path.startswith("\\\\"):
                user_file_path = "\\" + user_file_path

        return user_file_path

    @staticmethod
    def prefixes_from_project_number(project_number: str):
        """
        returns root directory prefix for given project number.
        eg project number 10638 returns 106xx, project number 9805A returns 98xx
        :param project_no: string project number
        :return: project directory root directory prefix for choosing correct root directory
        """
        project_no_prefix = project_number.split("-")[0]
        project_no_prefix = ''.join(i for i in project_no_prefix if i.isdigit())
        xx_level_prefix = project_no_prefix[:3]
        if len(project_no_prefix) <= 4:
            xx_level_prefix = project_no_prefix[:2]
        return xx_level_prefix + 'xx', project_no_prefix

    @staticmethod
    def file_code_from_destination_dir(destination_dir_name):
        """
        :param destination_dir_name: full destination directory name
        :return: string filing code
        """
        file_code = ''
        dir_name_index = 0
        while destination_dir_name[dir_name_index] != '-':
            file_code += destination_dir_name[dir_name_index]
            dir_name_index += 1
        
        return file_code.strip().upper()

    @staticmethod
    def mounted_path_to_networked_path(mounted_path, network_location):
        """

        :param mounted_path: string version of the path
        :param network_location:
        :return:
        """

        mounted_path = Path(mounted_path)
        new_path_list = [network_location] + list(mounted_path.parts[1:])
        new_network_path = os.path.join(*new_path_list)
        if not new_network_path.startswith(r"\\"):
            if new_network_path.startswith("/"):
                new_network_path = new_network_path.lstrip("/" + "\\")
            new_network_path = "\\\\" + new_network_path
        return new_network_path
    
    @staticmethod
    def user_path_from_db_data(file_server_directories, user_archives_location, user_location_networked = False, filename = None):
        """
        Build a user-facing Windows path from ``file_locations`` DB columns.

        Combines ``file_locations.file_server_directories`` (an archive-root-relative path)
        with the user-facing archive mount point (``USER_ARCHIVES_LOCATION`` config value)
        to produce a path the user can open directly in Windows Explorer.

        :param file_server_directories: ``file_locations.file_server_directories`` value.
        :param user_archives_location: User-facing mount point or UNC root from app config.
        :param user_location_networked: Force a ``\\\\`` UNC prefix on the result. Defaults to False.
        :param filename: ``files.filename`` value to append. When None, returns the directory path only.
        :return: Windows-style path, e.g. ``"\\\\fileserver\\Archives\\ClientFiles\\ProjectX\\report.pdf"``.
        """
        return FileServerUtils.relative_archive_path_to_user_path(
            relative_path=file_server_directories,
            user_archives_location=user_archives_location,
            user_location_networked=user_location_networked,
            filename=filename
        )

    @staticmethod
    def archive_relative_path(path_value, archives_location):
        """
        Convert a path under the archives root to a linux-style relative path.

        If the value is already relative, it is normalised to use forward slashes.
        If the value is absolute but not rooted at archives_location, the original value is returned.
        """
        if path_value is None:
            return path_value

        path_str = str(path_value).strip()
        if not path_str:
            return path_str

        relative_parts = FileServerUtils._relative_archive_path_parts(path_str, archives_location)
        if relative_parts is None:
            return path_str

        return "/".join(relative_parts)

    @staticmethod
    def archived_file_path_to_user_path(destination_path, archives_location, user_archives_location, user_location_networked = False):
        """
        Convert an archived_files.destination_path value to a user-facing Windows path.

        Expected values are linux-style relative paths under the archive root. Legacy absolute
        archive paths are also supported. Unexpected absolute paths are returned unchanged.
        """
        if destination_path is None:
            return destination_path

        path_str = str(destination_path).strip()
        if not path_str:
            return path_str

        relative_parts = FileServerUtils._relative_archive_path_parts(path_str, archives_location)
        if relative_parts is None:
            return path_str

        return FileServerUtils.relative_archive_path_to_user_path(
            relative_path="/".join(relative_parts),
            user_archives_location=user_archives_location,
            user_location_networked=user_location_networked
        )

    @staticmethod
    def app_path_to_user_path(app_path, archives_location, user_archives_location, user_location_networked = False):
        """
        Converts a full archive path stored using the app server's filesystem to a user-facing Windows path.

        The portion of the path rooted at archives_location is replaced with user_archives_location,
        and the remainder is joined using Windows path separators.
        """
        if not app_path:
            return app_path

        relative_parts = FileServerUtils._relative_archive_path_parts(app_path, archives_location)
        if relative_parts is None or not FileServerUtils._is_absolute_path(app_path):
            return str(app_path)

        return FileServerUtils.relative_archive_path_to_user_path(
            relative_path="/".join(relative_parts),
            user_archives_location=user_archives_location,
            user_location_networked=user_location_networked
        )

    @staticmethod
    def app_path_to_db_dir(app_path: str, archives_location: str) -> tuple[str, str]:
        """Convert an app filesystem path into canonical database directory prefixes.

        Args:
            app_path: String or path-like path beneath the configured archive
                root. Callers convert user-facing Windows paths before this step.
            archives_location: App-visible archive root, including the exact
                Linux mount-prefix spelling when running on Linux.

        Returns:
            A (directory, descendant_prefix) tuple using forward slashes. The
            second value adds a trailing slash for non-root directories; both
            values are '' at the archive root. Case and meaningful spaces remain.

        Raises:
            ValueError: The raw path contains '..', falls outside the archive
                root, or cannot be represented as an archive-relative directory.
            TypeError: A supplied value is not a supported string/path-like path.

        Notes:
            Validation is lexical: this performs no filesystem I/O and does not
            resolve symlinks. Only the relative suffix is normalized; the Linux
            mount prefix is not lowercased or rewritten.
        """
        path = os.fspath(app_path)
        if ".." in path.replace("\\", "/").split("/"):
            raise ValueError("Archive paths must not contain '..'.")
        root = os.path.abspath(archives_location)
        absolute = os.path.abspath(path)
        # commonpath checks components: '/archive-other' is not inside '/archive'.
        if os.path.commonpath([root, absolute]) != root:
            raise ValueError("Path is outside the archive root.")
        db_dir = FileLocationModel.normalize_directory(os.path.relpath(absolute, root))
        return db_dir, f"{db_dir}/" if db_dir else ''

    @staticmethod
    def app_path_to_db_location(app_path, archives_location):
        """Convert an app file path into validated location column values.

        Args:
            app_path: String or path-like full app path identifying a file.
            archives_location: App-visible archive root for directory conversion.

        Returns:
            A (directory, filename) tuple preserving supplied capitalization.
            Directory uses forward slashes and is '' for a root-level file.

        Raises:
            ValueError: Filename validation or parent-directory validation fails.
            TypeError: A supplied value is not a supported string/path-like path.

        Notes:
            Validate the raw basename before converting its parent so a trailing
            separator or '.' cannot become a different filename during path
            normalization. This performs no filesystem I/O or database writes.
        """
        filename = FileLocationModel.validate_filename(os.path.basename(app_path))
        directory, _ = FileServerUtils.app_path_to_db_dir(os.path.dirname(app_path), archives_location)
        return directory, filename

    @staticmethod
    def path_to_project_dir(project_number: Union[int, str], archives_location: str, create_new_project_dir: bool = False):
        """
        Given a project number and the location of the archives, attempts to construct a path to the project directory.
        @param project_number: project number
        @param archives_location: location of the archives file server
        @param create_new_project_dir: if True, will create a new project directory if one does not exist
        """
        
        def list_of_child_dirs(parent_directory_path):
            """Get a list of just the child directories given a parent directory path"""

            child_dirs = []

            for entry in os.scandir(parent_directory_path):
                if entry.is_dir():
                    child_dirs.append(entry.name)

            return child_dirs
        
        project_number = str(project_number)

        def proj_num_in_dir_name(directory_name: str):
            
            # The regex, `^{re.escape(project_number)}(?![\w-])`, matches the project number at the beginning of the string and
            # ensures that the next character is not a word character or a hyphen.
            pattern = re.compile(rf'^{re.escape(project_number)}(?![\w-])')
            return bool(pattern.search(directory_name))
            
            
        project_path_created = False
        xx_level_dir_prefix, project_num_prefix = FileServerUtils.prefixes_from_project_number(project_number)
        root_directories_list = list_of_child_dirs(archives_location)
        matching_root_dirs = [dir_name for dir_name in root_directories_list if
                                    dir_name.lower().startswith(xx_level_dir_prefix.lower())]
        
        # if we have more than one matching root dir we throw an error
        if len(matching_root_dirs) != 1:
            raise ArchivesPathException(f"Expected to find one directory that starts with {xx_level_dir_prefix} in the location {archives_location}. Found {len(matching_root_dirs)}")
                            
        # add the directory matching the xx level prefix for this project number
        project_path = os.path.join(archives_location, matching_root_dirs[0])
        # list of contents of xx level directory which are not files (ie directories in xx level directory)
        xx_dir_dirs = list_of_child_dirs(project_path)

        # lambda functions that check whether a directory name starts with either project number or
        # prefix respectively.
        prefix_in_dir_name = lambda dir_name: project_num_prefix == dir_name.split(" ")[0]
        dirs_matching_proj_num = [dir_name for dir_name in xx_dir_dirs if proj_num_in_dir_name(dir_name)]

        # if more than one directory starts with the same project number...
        if len(dirs_matching_proj_num) > 1:
            raise ArchivesPathException(f"More than one directory starts with the same project number, {project_number} in the location {project_path}.")
        
        # if no directories match the project number...
        if len(dirs_matching_proj_num) == 0:
            dirs_matching_prefix = [dir_name for dir_name in xx_dir_dirs if prefix_in_dir_name(dir_name)]
            if len(dirs_matching_prefix) > 1:
                raise ArchivesPathException(f"More than one directory starts with the same project number prefix, {project_num_prefix} in the location {project_path}.")

            # if there is no project number or prefix directory at the 'xx' level, it will need to be made
            if len(dirs_matching_prefix) == 0:
                if create_new_project_dir:
                    project_path = os.path.join(project_path, project_num_prefix)
                    project_path = os.path.join(project_path, project_number)
                    os.makedirs(project_path)
                    project_path_created = True
                    return project_path, project_path_created

                return None, project_path_created

            if len(dirs_matching_prefix) == 1:
                # if a dir exists that does begin with the prefix, we'll add it to our path and look again for
                # directories that begin with the project number #TODO ..and prefix again too?

                project_path = os.path.join(project_path, dirs_matching_prefix[0])
                prefix_dir_dirs = list_of_child_dirs(project_path)
                dirs_matching_proj_num = [dir_name for dir_name in prefix_dir_dirs if
                                            proj_num_in_dir_name(dir_name)]
                
                if len(dirs_matching_proj_num) > 1:
                    raise ArchivesPathException(f"More than one directory starts with the same project number, {project_number} in the location {project_path}.")

                if len(dirs_matching_proj_num) == 0:
                    if create_new_project_dir:
                        project_path = os.path.join(project_path, project_number)
                        os.makedirs(project_path)
                        project_path_created = True
                        return project_path, project_path_created

                    return None, project_path_created
                
                if len(dirs_matching_proj_num) == 1:
                    project_path = os.path.join(project_path, dirs_matching_proj_num[0])
                    return project_path, project_path_created
            
            if len(dirs_matching_proj_num) == 1:
                        project_path = os.path.join(project_path, dirs_matching_proj_num[0])
                        return project_path, project_path_created
            
        # if we do find a dir that corresponds with the project number...
        if len(dirs_matching_proj_num) == 1:
            project_path = os.path.join(project_path, dirs_matching_proj_num[0])
            #look for another project number directory in the dirs of this project number directory
            proj_num_dir_dirs = list_of_child_dirs(project_path)
            dirs_matching_proj_num = [dir_name for dir_name in proj_num_dir_dirs if proj_num_in_dir_name(dir_name)]

            # if more than one directory starts with the same project number...
            if len(dirs_matching_proj_num) > 1:
                raise ArchivesPathException(f"More than one directory starts with the same project number, {project_number} in the location {project_path}.")
            
            if len(dirs_matching_proj_num) == 0:
                
                # this function defaults to nesting a project number witihin its prefix directory
                if create_new_project_dir:
                    project_path = os.path.join(project_path, project_number)
                    os.makedirs(project_path)
                    project_path_created = True
                    return project_path, project_path_created

                return project_path, project_path_created
                

            else:
                project_path = os.path.join(project_path, dirs_matching_proj_num[0])
        
        return project_path, project_path_created


class FlaskAppUtils:
    """
    To provide additional context for utility functions, they are organized as static methods under classes.
    This class is for utility functions that are specific to the flask application.
    """

    @staticmethod
    def validate_unique_query_parameters(query_args, allowed_parameters):
        """Reject unsupported or repeated URL parameters before interpreting them."""
        supplied = set(query_args.keys())
        unknown = supplied - set(allowed_parameters)
        if unknown:
            raise RequestParameterValidationError(
                "Unknown query parameter(s): " + ", ".join(sorted(unknown))
            )
        for name in supplied:
            if len(query_args.getlist(name)) > 1:
                raise RequestParameterValidationError(
                    f"{name} must be supplied only once."
                )

    @staticmethod
    def roles_required(roles: list[str]):
        """
        This function is a Flask decorator that restricts access to a route to only users with certain roles. The roles
        parameter is a list of allowed roles. The decorator takes a function func as an argument and returns a new function
        that wraps the original function.

        When the wrapped function is called, the user's roles are retrieved and split into a list of individual roles. If
        the user has at least one role and at least one of those roles is in the roles list, the original function func is
        called with the original arguments and keyword arguments. Otherwise, the user is shown a warning message and
        redirected to the home page.

        :param roles: list of the roles that can access the endpoint
        :return: actual decorator function
        """

        def decorator(func):
            @wraps(func)
            def wrap(*args, **kwargs):
                # if the user has at least a single role and at least one of the user roles is in roles...
                if hasattr(current_user, 'roles') and [role for role in roles if role in current_user.roles.split(",")]:
                    return func(*args, **kwargs)
                
                else:
                    mssg = "Access Denied. Are you logged in? Do you have the correct account role to access this?"
                    flask.flash(mssg, 'warning')
                    return flask.redirect(flask.url_for('main.home'))

            return wrap

        return decorator
    

    @staticmethod
    def user_path_to_app_path(path_from_user, app: flask.app.Flask):
        """
        Uses setting from app config to convert a user entered path to a path that can be used by the application.
        Also checks if the path is a network url and if it is, maps it to the mounted location on the server.
        :param path_from_user: path or url string
        :param app: the flask app
        """

        def matches_network_url(some_path: str):
            """
            The function first defines a nested sub-function url_regex_matches, which takes a path and a list of URL patterns
            as input and returns a list of all matches of the URL patterns in the path. The URL patterns used are defined as
            network_url_patterns.

            Then the function finds all instances in the path that match one of the network url patterns, using the sub-function
            url_regex_matches. If no matches are found, the function confirms that the path is not a network URL and returns False.

            If matches are found, the function removes confounding characters and strings from the path and the matches,
            and checks whether any of the modified matches is at the beginning of the modified path. If a match is found,
            the function returns True, indicating that the path is a network URL. Otherwise, it returns False.
            @param some_path: path or url string
            @return: Bool
            """
            def url_regex_matches(pth: str, url_patterns):
                network_re_matches = []
                [network_re_matches.extend(re.findall(pattern, pth)) for pattern in url_patterns if re.findall(pattern, pth)]
                network_re_matches = list(set(network_re_matches))
                return network_re_matches

            # first find all instances in the path that match one of the network url patterns.
            url_regex_1 = r"([\w]{1,}[.]{1}[\w]{1,}[.]{1}[\w]{1,})"
            url_regex_2 = r"""
            \b                  # Word boundary
            (smb|nfs|ftp|ftps|)// # Protocol
            (?:[-\w.]+|[\d.]+)? # Host (domain or IP) 
            /[-\w.~/]+          # Path
            \b                  # Word boundary
            """
            network_url_patterns = [url_regex_1, url_regex_2]
            pattern_matches = url_regex_matches(pth=some_path, url_patterns=network_url_patterns)

            # if no regex patterns match anything, We have confirmed it is not a network path
            if not pattern_matches:
                return False

            # modify the path and url matches to remove confounding strings and chars.
            # Then see if the network url match is at the begining of the path
            modified_test_str = lambda input_str: re.sub(r'[^a-zA-Z0-9\.]|(file|http|https)', '', input_str).lower()
            test_path = modified_test_str(some_path)
            pattern_matches = [modified_test_str(match) for match in pattern_matches]
            is_network_url = any([test_path.startswith(match) for match in pattern_matches])
            return is_network_url

        # If we are not using a network url then the location prefix is the mount location on either a windows or
        # linux machine.
        if not matches_network_url(app.config.get('ARCHIVES_LOCATION')):

            if matches_network_url(path_from_user):
                # mapping a network url entered by the user to the linux mount location equivalent is a difficult problem.
                # Probably requires looking at how the server is mounted using linux 'mount' command
                raise Exception("Application limitation -- Unable to map from a network url location to a mounted location.")

            path_from_user = PureWindowsPath(path_from_user)
            user_path_list = list(path_from_user.parts)

            archives_location_for_app = app.config.get('ARCHIVES_LOCATION')
            server_mount_path_list = FileServerUtils.split_path(archives_location_for_app)
            user_server_location_list = FileServerUtils.split_path(app.config.get('USER_ARCHIVES_LOCATION'))
            
            # combine the paths to get thepath from the app to the user location
            local_path_list = server_mount_path_list + user_path_list[len(user_server_location_list):]
            app_path = os.path.join(*local_path_list)
            return app_path

        # following is for Windows machine. ie location_path_prefix is a local network url
        if matches_network_url(path_from_user):
            app_path = "\\\\" + path_from_user.lstrip("/" + "\\")
        # if the path is not a network url, we can map it to the network location
        if not matches_network_url(path_from_user):
            app_path = FileServerUtils.mounted_path_to_networked_path(mounted_path=path_from_user, network_location=archives_location_for_app)

        return app_path
    
    @staticmethod
    def create_temp_filepath(filename: str = None, unique_filepath: bool = True):
        """
        Return the temporary directory or a path within it, creating the directory.
        :param filename: optional filename; omit to return the directory itself.
        :param unique_filepath: append random digits if needed to avoid an existing filename.
        """
        temp_location_dirs = ["archives_application", "static", "temp_files"]
        temp_location = os.path.join(os.getcwd(), *temp_location_dirs)

        os.makedirs(temp_location, exist_ok=True)

        # if no filename is provided, return the path to the temp file directory
        if not filename:
            return temp_location

        temp_path = os.path.join(temp_location, filename)

        # if the file already exists, add a random number to the end of the filename
        while unique_filepath and os.path.exists(temp_path):
            filename_parts = filename.split(".")
            if len(filename_parts) > 1:
                filename_parts[-2] += str(random.randint(0, 1000000))
            else:
                filename_parts[0] += str(random.randint(0, 1000000))
            filename = ".".join(filename_parts)
            temp_path = os.path.join(temp_location, filename)
        
        return temp_path

    @staticmethod
    def db_query_to_df(query: flask_sqlalchemy.query.Query, dataframe_size_limit= None, query_count_concern_threshold = 100000):
        """
        Converts a sqlalchemy query to a pandas dataframe. checks the size of the dataframe and raises a ValueError if it is too large.
        :param query: the sqlalchemy query to be converted
        :param dataframe_size_limit: the maximum size of the dataframe in bytes. If the dataframe is larger than this, a ValueError will be raised.
        :param query_count_concern_threshold: the number of rows in the query that will trigger an estimation of the query size.
        """
        
        def get_row_size_estimate(sample_size = 50):
            """
            Creates a random sample of rows from the query and returns the average size of the rows in bytes.
            """
            subquery = query.order_by(func.random()).limit(sample_size).subquery()
            sample = select(subquery).execute().fetchall()
            sample_dict_list = [row._asdict() for row in sample]
            sample_df = pd.DataFrame(sample_dict_list)
            sample_average = sample_df.memory_usage(deep=True).sum() / sample_size
            return sample_average 
        
        # calculate a sensible dataframe size limit if one is not provided
        if not dataframe_size_limit:
            available_memory = psutil.virtual_memory().available
            memory_usage_buffer = 10000000 if (available_memory * .1) < 10000000 else available_memory * .1
            dataframe_size_limit = psutil.virtual_memory().available - memory_usage_buffer
        
        # check if the query results are too large to be returned as a dataframe
        query_results_count = query.count()
        if query_results_count > query_count_concern_threshold:
            total_df_size_estimate = get_row_size_estimate() * query_results_count
            if total_df_size_estimate > dataframe_size_limit:
                e_str = f"Query results are too large to be returned as a dataframe. \n Estimated size: {total_df_size_estimate} bytes \n Limit: {dataframe_size_limit} bytes \n Query results count: {query_results_count} \n Query: {query.statement}"
                raise ValueError(e_str)
        
        results = query.all()
        if not results:
            return pd.DataFrame()                                                                                                                                                   
        
        # Convert rows to dictionaries, handling both models and other results
        rows_as_dicts = []
        for row in results:
            if hasattr(row, '__dict__'):
                rows_as_dicts.append(row.__dict__)
            else:
                rows_as_dicts.append(dict(row))
        
        # Create the DataFrame from the list of dictionaries
        df = pd.DataFrame(rows_as_dicts)
        
        # drop the sqlalchemy state column if it exists
        state_col = '_sa_instance_state'
        if state_col in df.columns:
            df = df.drop(columns=[state_col])
        return df

    @staticmethod
    def debug_printing(to_print):
        """
        Prints a timestamped debug message to stderr.
        :param to_print: The message or object to output for debugging.
        """
        dt_stamp = datetime.now().strftime("%m/%d/%Y, %H:%M:%S")
        print(dt_stamp + "\n" + str(to_print), file=sys.stderr)

    @staticmethod
    def attempt_db_rollback(db: flask_sqlalchemy.extension.SQLAlchemy):
        """
        Attempts to rollback the database session. Exceptions are generllay raised when there are no changes to rollback.
        """
        try:
            db.session.rollback()
        except:
            pass

    @staticmethod   
    def has_admin_role(usr: UserModel):
        """
        Checks if a user has admin role
        """
        if not hasattr(usr, 'roles'):
            return False
        
        return any([admin_str in usr.roles.split(",") for admin_str in ['admin', 'ADMIN']])

    @staticmethod
    def authenticate_active_api_user():
        """Return an active user authenticated by session or HTTP Basic credentials.

        This is the shared authentication policy for read-only APIs that expose
        archive or business data. An active Flask-Login session takes precedence.
        Otherwise, the request must use HTTP Basic authentication with an existing
        user's email and application password. The function returns ``None`` for
        missing, malformed, inactive, or invalid credentials; routes are
        responsible for converting that result into their public ``401`` response.

        Basic credentials are intentionally read only from the HTTP Authorization
        header, never from query parameters or a JSON body. Deployments must use
        HTTPS for requests that use this authentication method.
        """
        if current_user.is_authenticated and getattr(current_user, "active", False):
            return current_user

        authorization = flask.request.authorization
        if not authorization or getattr(authorization, "type", "").lower() != "basic":
            return None
        if not isinstance(authorization.username, str) or not isinstance(authorization.password, str):
            return None

        # Keep this import local so this broadly imported utility module does not
        # add an application-package initialization dependency at module import time.
        from archives_application import bcrypt

        user = UserModel.query.filter_by(email=authorization.username).first()
        if (
            user
            and user.active
            and user.password
            and bcrypt.check_password_hash(user.password, authorization.password)
        ):
            return user
        return None
    
    @staticmethod
    def retrieve_request_param(
        param_name: str,
        default_value=None,
        *,
        param_is_bool: bool = False,
    ):
        """
        Retrieve a parameter from the request, returning the default when absent.

        Looks in the URL query string, headers, form data, and a JSON object
        request body, in that order.

        When ``param_is_bool`` is true, accepts JSON booleans or the strings
        ``true`` and ``false`` (case-insensitive) and returns a Python bool.

        :param param_name: the name of the parameter to retrieve
        :param default_value: the value to return if the parameter is not found
        :param param_is_bool: parse the parameter as a strict boolean
        :return: the value of the parameter or the default value
        """
        param_value = flask.request.args.get(param_name)
        if param_value is None:
            param_value = flask.request.headers.get(param_name)
        if param_value is None:
            param_value = flask.request.form.get(param_name)
        if param_value is None and flask.request.is_json:
            json_data = flask.request.get_json(silent=True)
            if isinstance(json_data, dict):
                param_value = json_data.get(param_name)
        if param_value is None:
            return default_value

        if not param_is_bool:
            return param_value

        if isinstance(param_value, bool):
            return param_value

        if isinstance(param_value, str):
            normalized_value = param_value.strip().lower()
            if normalized_value == "true":
                return True
            if normalized_value == "false":
                return False

        raise RequestParameterValidationError(
            f"{param_name} must be true or false."
        )
    
    @staticmethod
    def api_exception_subroutine(response_message, thrown_exception):
        """
        Subroutine for handling an exception and returning response code to api call.
        (In contrast to the web_exception_subroutine, which is for handling exceptions in the web app.)
        @param response_message: message sent with response code
        @param thrown_exception: exception that broke the 'try' conditional
        @return:
        """
        stack_trace = traceback.format_exc()
        flask.current_app.logger.exception('%s', thrown_exception)
        response_body = f"{response_message}\n{thrown_exception}\n\nStack trace:\n{stack_trace}"
        return flask.Response(response_body, status=500)
    
    @staticmethod
    def web_exception_subroutine(flash_message: str, thrown_exception: Exception, app_obj: flask.Flask):
        """
        Handle an exception arising during a standard (non-API) web request and provide a consistent UX
        plus centralized logging.

        This helper:
          1. Appends the string form of the exception to the supplied flash_message.
          2. Emits a Flask flash with category 'error' (for display in the UI).
          3. Logs the full exception (with traceback) to the provided application's logger.
          4. Redirects the user to the 'main.home' endpoint.

        Args:
            flash_message (str): A human-readable base message describing the context or failure.
            thrown_exception (Exception): The caught exception instance to report/log.
            app_obj (flask.Flask): The current Flask application object whose logger will record the error.

        Returns:
            flask.wrappers.Response: A redirect response object pointing to the home page.

        Side Effects:
            - Adds a flash message to the user's session.
            - Writes an error log entry (with traceback) to the application logger.

        Typical Usage Pattern:
            try:
                # risky operation
                ...
            except Exception as e:
                return FlaskAppUtils.web_exception_subroutine(
                    flash_message="Failed generating report",
                    thrown_exception=e,
                    app_obj=flask.current_app
                )

        Security Consideration:
            The full exception string is appended to the flashed message. If exceptions may contain
            sensitive data, sanitize or generalize before passing here.

        Notes:
            Designed for interactive browser flows. For JSON / API contexts prefer api_exception_subroutine().
        """
        flash_message = flash_message + f": {thrown_exception}"
        flask.flash(flash_message, 'error')
        app_obj.logger.error(thrown_exception, exc_info=True)
        return flask.redirect(flask.url_for('main.home'))


class FilesUtils:
    """
    To provide additional context for utility functions, they are organized as static methods under classes.
    This class is for utility functions that are for files.
    """

    @staticmethod
    def open_file_with_system_application(filepath):
        """
        System agnostic file opener
        :param filepath: str path to file that will be opened
        :return:
        """

        system_identifier = sys.platform
        if system_identifier.lower().startswith("linux"):
            subprocess.call(('xdg-open', filepath))
            return
        if system_identifier.lower().startswith("darwin"):
            subprocess.call(('open', filepath))
            return
        else:
            os.startfile(filepath)
            return

    @staticmethod
    def cleanse_filename(proposed_filename: str):
        """
        Cleanses a proposed filename by removing newlines, illegal filesystem characters, and non-ASCII (unicode) characters.
        :param proposed_filename: The filename to cleanse.
        :return: The cleaned filename safe for use on most file systems.
        """
        clean_filename = proposed_filename.replace('\n', '')
        clean_filename = "".join(i for i in clean_filename if i not in "\\/:*?<>|")
        clean_filename = clean_filename.strip()
        clean_filename = sanitize_unicode(clean_filename)
        return clean_filename

    @staticmethod
    def pdf_preview_image(pdf_path, image_destination, max_width=1080, output_path=None):
        """
        Generates a PNG preview image for the first page of a PDF file.
        :param pdf_path: Path to the source PDF file.
        :param image_destination: Directory to save the generated PNG preview.
        :param max_width: Maximum width of the output image in pixels; image is resized if wider.
        :param output_path: Optional explicit path for the PNG preview.
        :return: Path to the generated PNG file.
        :raises ValueError: If the PDF has no pages.
        """
        
        # Turn the pdf filename into equivalent png filename and create destination path
        pdf_filename = FileServerUtils.split_path(pdf_path)[-1]
        preview_filename = ".".join(pdf_filename.split(".")[:-1])
        preview_filename += ".png"
        output_path = output_path or os.path.join(image_destination, preview_filename)
        try:
            with fitz.open(pdf_path) as fitz_doc:
                if fitz_doc.page_count == 0:
                    raise ValueError("No pages in pdf")
                
                page_pix_map = fitz_doc.load_page(0).get_pixmap()
                mode = "RGBA" if page_pix_map.alpha else "RGB"
                page_img = Image.frombytes(mode=mode,
                                           size=[page_pix_map.width, page_pix_map.height],
                                           data=page_pix_map.samples)

                # free C-level memory for the pixmap immediately
                del page_pix_map

                # if the preview image is beyond our max_width we resize it to that max_width
                if page_img.width > max_width:
                    max_width_percent = (max_width / float(page_img.size[0]))
                    hsize = int((float(page_img.size[1]) * float(max_width_percent)))
                    page_img = page_img.resize((max_width, hsize), Image.LANCZOS)

                page_img.save(output_path)
        
        except Exception as e:
            raise e

        return output_path

    @staticmethod
    def convert_tiff(tiff_path: str, destination_directory: str = None, output_file_type: str = 'jpg', max_width=1080, output_path: str = None):
        """
        Converts a tiff file to a jpg or png file. If a destination directory is not provided, the converted file will be
        saved in the same directory as the original file. If a destination directory is provided, the converted file will
        be saved in that directory. The converted file will have the same name as the original file, except with the
        extension changed to the output_file_type.
        :param tiff_path: path to the tiff file to be converted
        :param destination_directory: directory to save the converted file in
        :param output_file_type: the type of file to convert to. Must be either 'jpg' or 'png'
        :param output_path: Optional explicit path for the converted image.
        :param max_width: the maximum width of the converted file in pixels
        :return: path to the converted file
        """
        # We are setting the max image pixels to None because the default value is too small
        # for some of the tiff files we are working with (blueprints).
        Image.MAX_IMAGE_PIXELS = None

        if output_file_type.lower() not in ['jpg', 'png']:
            raise ValueError("output_file_type must be either 'jpg' or 'png'")
        
        if not destination_directory:
            destination_directory = os.path.dirname(tiff_path)
        
        tiff_filename = os.path.basename(tiff_path)
        converted_filename = ".".join(tiff_filename.split(".")[:-1]) + "." + output_file_type
        converted_path = output_path or os.path.join(destination_directory, converted_filename)

        with Image.open(tiff_path) as tiff:
            
            if output_file_type == 'jpg':
                # not recommended to use pillow to convert tiff to jpg.
                tiff.save(converted_path, 'JPEG', quality=90)
            
            else:
                tiff.save(converted_path, output_file_type.upper())
        return converted_path

    @staticmethod
    def get_hash(filepath, hash_algo=hashlib.sha1, check_progress=None):
        """
        Compute a cryptographic (or checksum) hash digest of a file's byte content.

        The file is read incrementally in fixed-size chunks to avoid loading large files
        entirely into memory. By default SHA-1 is used, but any hashlib-compatible constructor
        (e.g., hashlib.md5, hashlib.sha256) can be supplied.

        Args:
            filepath (str | os.PathLike): Path to the file whose contents will be hashed.
            hash_algo (Callable[[], 'hashlib._Hash']): A zero-argument callable returning a hash object
                supporting .update(bytes) and .hexdigest(). Defaults to hashlib.sha1.
            check_progress (Callable[[], None] | None): Optional progress/deadline callback.
                Called before each read and before returning; exceptions abort the hash.

        Returns:
            str: The hexadecimal string digest of the file contents.

        Raises:
            FileNotFoundError: If the file does not exist.
            PermissionError: If the file cannot be read due to OS permissions.
            OSError: For other I/O related errors encountered during reading.

        Examples:
            >>> FilesUtils.get_hash("document.pdf")
            'd3486ae9136e7856bc42212385ea797094475802'
            >>> FilesUtils.get_hash("image.png", hashlib.sha256)
            '3b1f6a9b7b2d...'

        Performance Notes:
            - Reads use 1024 bytes normally, or 1 MiB with a progress callback to
              keep deadline/heartbeat overhead small for large scrape inputs.
            - The function streams the file; memory footprint remains small regardless of file size.

        Warning:
            This function reads a live file without checking whether it changed during
            the read. A copy, overwrite, or edit in progress could produce a hash of
            incomplete or changing content.

        Security Notes:
            - SHA-1 is no longer recommended for collision resistance in security-sensitive contexts.
              Prefer hashlib.sha256 or stronger for integrity/security validation.
        """
        chunk_size = 1024 * 1024 if check_progress is not None else 1024
        hashobj = hash_algo()
        with open(filepath, "rb") as stream:
            while True:
                if check_progress is not None:
                    check_progress()
                chunk = stream.read(chunk_size)
                if not chunk:
                    break
                hashobj.update(chunk)

        if check_progress is not None:
            check_progress()
        return hashobj.hexdigest()


class RQTaskUtils:
    """
    To provide additional context for utility functions, they are organized as static methods under classes.
    This class is for utility functions that are specific to using the rq task queue.
    """

    @staticmethod
    def enqueue_new_task(db, enqueued_function: callable, task_kwargs: Union[dict, None] = None,
                         enqueue_call_kwargs: Union[dict, None] = None,
                         task_info: Union[dict, None] = None,
                         timeout: Union[int, None] = None, record_before_enqueue: bool = False):
        """
        Adds a function to the rq task queue to be executed asynchronously. The function must have a paramater called 'queue_id' which will
        give the function access to the task id of the rq task. This can be used for updating the status of the task in the database.
        :param function: function to be executed
        :param function_kwargs: keyword arguments for the function
        :param timeout: timeout for the function. Measured in seconds.
        :param record_before_enqueue: commit tracking before publishing the job.
            A queue error leaves the reservation in place because publication
            may have succeeded despite a lost response; an operator must check.
        :return: Dictionary containing information about the task, including the task id.
        """
        
        # Copy caller-provided mappings so adding queue-specific data below does not mutate them.
        task_kwargs = dict(task_kwargs) if task_kwargs is not None else {}
        enqueue_call_kwargs = dict(enqueue_call_kwargs) if enqueue_call_kwargs is not None else {}
        task_info = dict(task_info) if task_info is not None else {}

        def random_string(length=5):
            """
            sub-function to generate a random string of a given length.
            Used for creating unique task ids here.
            """
            chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'
            return ''.join(random.choice(chars) for _ in range(length))


        job_id = f"{enqueued_function.__name__}_{datetime.now().strftime(r'%Y%m%d%H%M%S')}"
        if record_before_enqueue:
            job_id += '_' + uuid.uuid4().hex
        
        # Check if job_id already exists in the database. If it does, add a random string to the end of it.
        while db.session.query(WorkerTaskModel).filter(WorkerTaskModel.task_id == job_id).first():
            job_id = f"{enqueued_function.__name__}_{datetime.now().strftime(r'%Y%m%d%H%M%S')}_{random_string()}"
            
        task_kwargs['queue_id'] = job_id

        # An explicitly supplied enqueue_call_kwargs timeout takes precedence,
        # including values that are falsey.
        if 'timeout' not in enqueue_call_kwargs:
            enqueue_call_kwargs['timeout'] = timeout

        enqueue_call_kwargs['job_id'] = job_id
        enqueue_call_kwargs['func'] = enqueued_function
        enqueue_call_kwargs['kwargs'] = task_kwargs
        if record_before_enqueue:
            now = datetime.now()
            db.session.add(WorkerTaskModel(task_id=job_id, time_enqueued=now,
                                           time_updated=now, origin=flask.current_app.q.name,
                                           function_name=enqueued_function.__name__, status='queued',
                                           status_details=task_info))
            db.session.commit()
        try:
            task = flask.current_app.q.enqueue_call(**enqueue_call_kwargs)

        except Exception as error:
            if record_before_enqueue:
                raise RuntimeError(f"Could not confirm queue submission for job {job_id}. "
                                   "The selected files remain reserved; contact an administrator to check the job.") from error
            if isinstance(error, redis.exceptions.ConnectionError):
                raise ConnectionError("Failed to connect to the key-value store. Please ensure that the service is running and accessible.") from error
            raise

        if not record_before_enqueue:
            now = datetime.now()
            new_task_record = WorkerTaskModel(task_id=job_id,
                                              time_enqueued=now,
                                              time_updated=now,
                                              origin=task.origin,
                                              function_name=enqueued_function.__name__,
                                              status="queued",
                                              status_details=task_info)
            db.session.add(new_task_record)
            db.session.commit()
        results = task.__dict__
        results["task_id"] = job_id
        return results
    
    @staticmethod
    def update_task_subroutine(sql_db, q_id, new_status=None, status_details=None):
        """
        Updates the status of a task in the database.
        :param task_id: the id of the task to be updated
        :param new_status: the new status of the task
        """
        task_db_updates = {"time_updated": datetime.now()}
        if status_details is not None:
            task_db_updates["status_details"] = status_details
        
        if new_status:
            task_db_updates["status"] = new_status

        sql_db.session.query(WorkerTaskModel).filter(WorkerTaskModel.task_id == q_id).update(task_db_updates)
        sql_db.session.commit()

    @staticmethod
    def initiate_task_subroutine(q_id, sql_db, task_result=None):
        """
        Updates the database to indicate that the task has started. 
        This is meant to be called at the begining of a task sent to the rq worker.
        :param q_id: the task id of the task being executed
        :param sql_db: the database object
        :param start_task_db_updates: dictionary of updates to be made to the database
        """
        now = datetime.now()
        start_task_db_updates = {"status": 'started', "status_details": task_result if task_result is not None else {},
                                "time_started": now, "time_updated": now}
        sql_db.session.query(WorkerTaskModel).filter(WorkerTaskModel.task_id == q_id).update(start_task_db_updates)
        sql_db.session.commit()

    @staticmethod
    def complete_task_subroutine(q_id, sql_db, task_result):
        """
        Updates the database to indicate that the task has completed.
        This is meant to be called at the end of a task sent to the rq worker.
        :param q_id: the task id of the task being executed
        :param sql_db: the database object
        """
        # update the database to indicate that the task has completed
        now = datetime.now()
        task_db_updates = {"status": 'finished', "status_details": task_result,
                           "time_completed": now, "time_updated": now}
        sql_db.session.query(WorkerTaskModel).filter(WorkerTaskModel.task_id == q_id).update(task_db_updates)
        sql_db.session.commit()

    @staticmethod
    def failed_task_subroutine(q_id, sql_db, task_result):
        """
        Updates the database to indicate that the task has failed.
        This is meant to be called at after an exception is raised in a task sent to the rq worker.
        :param q_id: the task id of the task being executed
        :param sql_db: the database object
        :param task_result: dicionary data from the task having run
        """
        now = datetime.now()
        task_db_updates = {"status": 'failed', "status_details": task_result,
                           "time_completed": now, "time_updated": now}
        sql_db.session.query(WorkerTaskModel).filter(WorkerTaskModel.task_id == q_id).update(task_db_updates)
        sql_db.session.commit()


class WorkerTaskProgress:
    """Persist worker snapshots at explicit transaction boundaries.

    This helper uses the caller's database session: saving commits, so callers
    must first commit or roll back their work. It schedules no background writes.
    Tasks own their result fields, checkpoint semantics, and error handling.
    Set elapsed_key=None for tasks that maintain their own timing fields.
    """

    def __init__(self, sql_db, queue_id, details, *, clock=None, elapsed_key="Time Elapsed"):
        self.db = sql_db
        self.queue_id = queue_id
        self.details = details
        self.clock = clock if clock is not None else time.monotonic
        self.elapsed_key = elapsed_key
        self.start_time = self.clock()
        self.last_update = self.start_time

    def start(self):
        RQTaskUtils.initiate_task_subroutine(
            q_id=self.queue_id, sql_db=self.db, task_result=self.details)

    def _refresh_elapsed(self, now):
        if self.elapsed_key is not None:
            self.details[self.elapsed_key] = f"{now - self.start_time:.3f}s"

    def save(self, force=False):
        """Save on demand or after 30 seconds of returning work; errors propagate."""
        now = self.clock()
        if force or now - self.last_update >= 30:
            self._refresh_elapsed(now)
            RQTaskUtils.update_task_subroutine(
                sql_db=self.db, q_id=self.queue_id, status_details=self.details)
            self.last_update = now

    def set_phase(self, phase, *, key="Phase"):
        self.details[key] = phase
        self.save(force=True)

    def complete(self):
        self._refresh_elapsed(self.clock())
        RQTaskUtils.complete_task_subroutine(
            q_id=self.queue_id, sql_db=self.db, task_result=self.details)

    def fail(self):
        """Best-effort failure save; the caller must re-raise its original error."""
        self._refresh_elapsed(self.clock())
        try:
            self.db.session.rollback()
            RQTaskUtils.failed_task_subroutine(
                q_id=self.queue_id, sql_db=self.db, task_result=self.details)
        except Exception:
            flask.current_app.logger.exception("Could not save failed worker task %s", self.queue_id)


class ArchivesPathException(Exception):
    """Exception raised for errors in the structure of the archives server."""
    def __init__(self, message):
        super().__init__(message)
