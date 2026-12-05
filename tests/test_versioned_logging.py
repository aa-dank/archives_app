"""Verify actual web, task, worker, and SQL output without external services."""

import io
import logging
import os
import runpy
import traceback

import pytest
import rq
from flask import get_flashed_messages
from flask.logging import default_handler
from rq.logutils import setup_loghandlers
from sqlalchemy import text

from archives_application import VERSION, app_config, create_app, db, utils
from archives_application.archiver import routes as archiver_routes
from archives_application.main.routes import toggle_sql_logging


class Config:
    TESTING = True
    SECRET_KEY = 'logging-test'
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    GOOGLE_CLIENT_ID = 'logging-test'
    KEY_VALUE_STORE_URL = 'redis://unused.test:6379/0'


@pytest.fixture()
def isolated_logging():
    """Restore process-global logging, including handlers installed by pytest."""
    names = ('', 'archives_application', 'gunicorn.error', 'gunicorn.access',
             'rq', 'rq.worker', 'rq.job', 'sqlalchemy.engine',
             'sqlalchemy.engine.Engine', 'sqlalchemy.pool',
             'sqlalchemy.pool.impl.SingletonThreadPool')
    states = []
    for name in names:
        logger = logging.getLogger(name)
        states.append((logger, logger.handlers, logger.level, logger.propagate, logger.disabled))
        logger.handlers = []
        logger.setLevel(logging.WARNING if not name else logging.NOTSET)
        logger.propagate = not name.startswith('gunicorn.')
        logger.disabled = False
    def reset_handlers():
        # Pytest attaches capture handlers again at test-call time, including
        # to non-propagating Gunicorn loggers. Clear those before each scenario.
        for logger, *_ in states:
            logger.handlers.clear()

    yield reset_handlers
    for logger, handlers, level, propagate, disabled in states:
        for handler in logger.handlers:
            if handler is not default_handler:
                handler.close()
        logger.handlers = handlers
        logger.setLevel(level)
        logger.propagate = propagate
        logger.disabled = disabled


def test_local_web_and_root_task_output_survive_reinitialization(isolated_logging, capsys):
    """Local startup needs no Gunicorn and exceptions keep their tracebacks."""
    isolated_logging()
    logging.getLogger('archives_application').addHandler(default_handler)
    app = create_app(Config)
    create_app(Config)
    app.logger.info('web-version-marker')
    logging.info('task-version-marker')
    try:
        raise ValueError('traceback-version-marker')
    except ValueError:
        app.logger.exception('error-version-marker')

    output = capsys.readouterr()
    assert output.out == ''
    for marker in ('web-version-marker', 'task-version-marker', 'error-version-marker'):
        lines = [line for line in output.err.splitlines() if marker in line]
        assert len(lines) == 1
        assert f'app_version={VERSION}' in lines[0]
    assert 'Traceback (most recent call last)' in output.err
    assert 'ValueError: traceback-version-marker' in output.err


def test_gunicorn_destinations_and_levels_are_reused(isolated_logging):
    """Web/task errors share Gunicorn's sink without an extra console copy."""
    isolated_logging()
    error_output, access_output = io.StringIO(), io.StringIO()
    error_handler = logging.StreamHandler(error_output)
    error_handler.setLevel(logging.WARNING)
    error_logger = logging.getLogger('gunicorn.error')
    error_logger.addHandler(error_handler)
    error_logger.setLevel(logging.WARNING)
    error_logger.propagate = True
    access_logger = logging.getLogger('gunicorn.access')
    access_logger.addHandler(logging.StreamHandler(access_output))
    access_logger.setLevel(logging.INFO)

    app = create_app(Config)
    create_app(Config)
    app.logger.info('suppressed-marker')
    app.logger.error('web-gunicorn-marker')
    logging.error('task-gunicorn-marker')
    error_logger.error('server-gunicorn-marker')
    access_logger.info('GET /logging-test 200')

    assert logging.getLogger().level == logging.WARNING
    assert error_handler.level == logging.WARNING
    assert 'suppressed-marker' not in error_output.getvalue()
    for marker in ('web-gunicorn-marker', 'task-gunicorn-marker', 'server-gunicorn-marker'):
        lines = [line for line in error_output.getvalue().splitlines() if marker in line]
        assert len(lines) == 1 and f'app_version={VERSION}' in lines[0]
    assert f'app_version={VERSION}' in access_output.getvalue()
    assert 'GET /logging-test 200' in access_output.getvalue()


def test_existing_root_destination_and_level_are_preserved(isolated_logging):
    isolated_logging()
    output = io.StringIO()
    root = logging.getLogger()
    root.addHandler(logging.StreamHandler(output))
    root.setLevel(logging.ERROR)
    app = create_app(Config)
    app.logger.warning('suppressed-marker')
    app.logger.error('configured-root-marker')
    assert root.level == logging.ERROR
    assert len(root.handlers) == 1
    assert 'suppressed-marker' not in output.getvalue()
    assert f'app_version={VERSION}' in output.getvalue()
    assert output.getvalue().count('configured-root-marker') == 1


def test_formatter_identifies_utc_time_process_logger_and_source(isolated_logging):
    isolated_logging()
    formatter = app_config.setup_logging(VERSION)
    record = logging.LogRecord('rq.worker', logging.ERROR, '/app/task.py', 42,
                               'task failed', (), None)
    record.created = 0.123
    record.msecs = 123

    assert formatter.format(record) == (
        f'[1970-01-01T00:00:00.123Z] ERROR app_version={VERSION} '
        f'logger=rq.worker pid={os.getpid()} in /app/task.py:42: task failed'
    )


def test_api_exception_logs_one_traceback_and_preserves_response(isolated_logging, capsys):
    isolated_logging()
    app = create_app(Config)
    with app.app_context():
        try:
            raise ValueError('api-failure-marker')
        except ValueError as error:
            expected_body = f'Operation failed\n{error}\n\nStack trace:\n{traceback.format_exc()}'
            response = utils.FlaskAppUtils.api_exception_subroutine('Operation failed', error)

    output = capsys.readouterr()
    assert output.out == ''
    assert output.err.count('Traceback (most recent call last):') == 1
    assert 'ValueError: api-failure-marker' in output.err
    assert f'app_version={VERSION}' in output.err
    assert response.status_code == 500
    assert response.get_data(as_text=True) == expected_body


def test_confirmation_failure_logs_traceback_and_preserves_redirect(isolated_logging, monkeypatch, capsys):
    isolated_logging()
    app = create_app(Config)

    def fail_to_record_task(*args, **kwargs):
        raise RuntimeError('confirmation-failure-marker')

    monkeypatch.setattr(archiver_routes.db.session, 'add', fail_to_record_task)
    with app.test_request_context('/test/confirm_files'):
        # Call the real handler, bypassing only its admin-role decorator.
        response = archiver_routes.test_confirm_files.__wrapped__()
        assert response.status_code == 302 and response.location == '/home'
        assert get_flashed_messages(with_categories=True) == [
            ('warning', 'Confirm file locations error: confirmation-failure-marker'),
        ]

    output = capsys.readouterr()
    assert output.out == ''
    assert 'Confirm file locations failed' in output.err
    assert 'RuntimeError: confirmation-failure-marker' in output.err
    assert output.err.count('Traceback (most recent call last):') == 1
    assert f'app_version={VERSION}' in output.err


def test_worker_entrypoint_and_rq_use_versioned_output(isolated_logging, monkeypatch, capsys):
    """Run the entry point with real RQ logging setup and no queue/network IO."""
    isolated_logging()
    connection = object()
    monkeypatch.setattr(app_config, 'key_value_store_url_from_config_file', lambda path: Config.KEY_VALUE_STORE_URL)
    monkeypatch.setattr('archives_application.key_value_store.rq_connection_from_url', lambda url: connection)
    monkeypatch.setattr(rq, 'Queue', lambda name='default', connection=None: name)

    class Worker:
        def __init__(self, queues, connection):
            assert queues == ['default']

        def work(self):
            for name in ('rq.worker', 'rq.job'):
                setup_loghandlers('INFO', name=name)
                logging.getLogger(name).info('%s-version-marker', name)
            # Importing an application's task module creates an app after RQ
            # starts. It must retain the same handler and avoid duplicate logs.
            create_app(Config)
            logging.error('worker-task-version-marker')

    monkeypatch.setattr(rq, 'Worker', Worker)
    runpy.run_path('worker.py', run_name='__main__')
    output = capsys.readouterr()
    assert output.out == ''
    for marker in ('Starting worker', 'Worker initialized; starting work',
                   'rq.worker-version-marker', 'rq.job-version-marker', 'worker-task-version-marker'):
        lines = [line for line in output.err.splitlines() if marker in line]
        assert len(lines) == 1 and f'app_version={VERSION}' in lines[0]


def test_sql_debug_output_is_versioned_once_per_destination(isolated_logging, tmp_path, capsys):
    """Exercise repeated startup, admin toggles, and real SQLite queries."""
    isolated_logging()
    class SQLConfig(Config):
        SQLALCHEMY_ECHO = True
        DATABASE_BACKUP_LOCATION = str(tmp_path)
        SQLALCHEMY_LOG_FILE = 'sql.log'

    create_app(SQLConfig)
    app = create_app(SQLConfig)
    with app.app_context():
        db.session.execute(text('SELECT 42 AS sql_version_marker'))
        db.session.rollback()
        # Exercise the real admin handler, bypassing only its auth decorator.
        response = toggle_sql_logging.__wrapped__()
        assert response.get_json()['sql logging'] is False
        db.session.execute(text('SELECT 42 AS disabled_sql_marker'))
        db.session.rollback()
        response = toggle_sql_logging.__wrapped__()
        assert response.get_json()['sql logging'] is True
        db.session.execute(text('SELECT 42 AS admin_sql_version_marker'))
        db.session.rollback()
    output = capsys.readouterr()
    assert output.out == ''
    for value in (output.err, (tmp_path / 'sql.log').read_text()):
        assert 'disabled_sql_marker' not in value
        for marker in ('sql_version_marker', 'admin_sql_version_marker'):
            lines = [line for line in value.splitlines() if f'SELECT 42 AS {marker}' in line]
            assert len(lines) == 1 and f'app_version={VERSION}' in lines[0]
