"""Database-backed inbox reservations and batch result visibility."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from archives_application import db
from archives_application.models import UserModel, WorkerTaskModel


@pytest.fixture
def app(make_app, tmp_path):
    inbox = tmp_path / 'inbox'
    (inbox / 'reader').mkdir(parents=True)
    app = make_app(TESTING=True, WTF_CSRF_ENABLED=False,
                   ARCHIVIST_INBOX_LOCATION=str(inbox), DIRECTORY_CHOICES=['A - General'])
    with app.app_context():
        UserModel.__table__.create(db.engine)
        WorkerTaskModel.__table__.create(db.engine)
        db.session.add(UserModel(id=1, email='reader@example.org', active=True, roles='ARCHIVIST'))
        db.session.commit()
        yield app
        db.session.remove()
        db.engine.dispose()


def login(client):
    with client.session_transaction() as session:
        session['_user_id'] = '1'
        session['_fresh'] = True
        session['reader@example.org'] = {}


def record(task_id, status, user_id, items, offset=0):
    db.session.add(WorkerTaskModel(task_id=task_id, function_name='batch_process_inbox_task',
        time_enqueued=datetime.now() + timedelta(seconds=offset), origin='default', status=status,
        status_details={'user_id': str(user_id), 'items_to_archived': items, 'errors': []}))
    db.session.commit()


def test_inbox_hides_active_and_explains_finished_failure(app, tmp_path):
    inbox = tmp_path / 'inbox' / 'reader'
    for name in ('active.txt', 'failed.txt', 'other.txt'):
        (inbox / name).write_text(name)
    record('running', 'started', 1, {'active.txt': {'archived': False}})
    record('done', 'finished', 1, {'failed.txt': {'archived': False, 'error': 'Destination unavailable'}})
    record('other-user', 'started', 2, {'other.txt': {'archived': False}})
    client = app.test_client()
    login(client)
    response = client.get('/batch_process_inbox')
    assert response.status_code == 200
    assert b'active.txt' not in response.data
    assert b'failed.txt' in response.data and b'Destination unavailable' in response.data
    assert b'other.txt' in response.data
    with client.session_transaction() as session:
        assert 'files_enqueued_in_batch' not in session['reader@example.org']


def test_batch_records_reservation_before_queue_and_rejects_resubmission(app, tmp_path):
    (tmp_path / 'inbox' / 'reader' / 'report.txt').write_text('report')
    class Queue:
        name = 'default'
        def enqueue_call(self, **kwargs):
            task = WorkerTaskModel.query.filter_by(task_id=kwargs['job_id']).one()
            assert task.status == 'queued'
            assert task.status_details['user_id'] == '1'
            assert 'report.txt' in task.status_details['items_to_archived']
            return SimpleNamespace(_id=kwargs['job_id'], origin=self.name)
    app.q = Queue()
    client = app.test_client()
    login(client)
    data = {'project_number': '1234-001', 'destination_directory': 'A - General',
            'items_to_archive': 'report.txt'}
    assert client.post('/batch_process_inbox', data=data).status_code == 302
    assert WorkerTaskModel.query.count() == 1
    assert b'report.txt' not in client.get('/batch_process_inbox').data
    with client.session_transaction() as session:
        assert 'files_enqueued_in_batch' not in session['reader@example.org']
    client.post('/batch_process_inbox', data=data)
    assert WorkerTaskModel.query.count() == 1


def test_worker_records_failure_and_inbox_item_displays_it(app, tmp_path, monkeypatch):
    from archives_application.archiver import archiver_tasks, routes
    from archives_application.archiver.archival_file import ArchivalFile
    (tmp_path / 'inbox' / 'reader' / 'report.txt').write_text('report')
    record('job', 'queued', 1, {'report.txt': {'archived': False}})
    monkeypatch.setattr(archiver_tasks, 'app', app)
    monkeypatch.setattr(routes, 'find_indexed_file_by_path', lambda path: None)
    monkeypatch.setattr(ArchivalFile, 'archive_in_destination',
                        lambda self: (False, OSError('Destination is unavailable')))
    result = archiver_tasks.batch_process_inbox_task(
        user_id=1, inbox_path=str(tmp_path / 'inbox' / 'reader'), notes='',
        items_to_archive=['report.txt'], project_number='1234-001',
        destination_dir='A - General', destination_path='', queue_id='job')
    task = WorkerTaskModel.query.filter_by(task_id='job').one()
    assert task.status == 'finished'
    assert task.status_details['user_id'] == '1'
    assert result['items_to_archived']['report.txt']['error'] == 'Destination is unavailable'
    assert (tmp_path / 'inbox' / 'reader' / 'report.txt').exists()
    client = app.test_client()
    login(client)
    response = client.get('/inbox_item')
    assert response.status_code == 200
    assert b'Destination is unavailable' in response.data


def test_uncertain_enqueue_keeps_reservation_and_reports_job(app, tmp_path):
    (tmp_path / 'inbox' / 'reader' / 'report.txt').write_text('report')
    class Queue:
        name = 'default'
        def enqueue_call(self, **kwargs):
            raise OSError('connection lost')
    app.q = Queue()
    client = app.test_client()
    login(client)
    response = client.post('/batch_process_inbox', data={
        'project_number': '1234-001', 'destination_directory': 'A - General',
        'items_to_archive': 'report.txt'}, follow_redirects=True)
    task = WorkerTaskModel.query.one()
    assert task.status == 'queued'
    assert task.task_id.encode() in response.data
    assert b'contact an administrator' in response.data
    assert b'report.txt' not in client.get('/batch_process_inbox').data


def test_cleanup_keeps_active_batches(app, monkeypatch):
    from archives_application.main import main_tasks
    old = datetime.now() - timedelta(days=400)
    for name, status in [('queued', 'queued'), ('started', 'started'), ('finished', 'finished')]:
        db.session.add(WorkerTaskModel(task_id=name, function_name='batch_process_inbox_task',
                                      time_enqueued=old, origin='default', status=status))
    db.session.commit()
    monkeypatch.setattr(main_tasks, 'app', app)
    custodian = main_tasks.AppCustodian(3, 2, {'batch_process_inbox_task': 365})
    custodian._task_records_clean_up_task(queue_id='maintenance')
    assert {task.task_id for task in WorkerTaskModel.query.all()} == {'queued', 'started'}


def test_shared_inbox_reservation_hides_file_for_other_user(app, tmp_path):
    inbox = tmp_path / 'inbox' / 'reader'
    (inbox / 'reserved.txt').write_text('reserved')
    (inbox / 'available.txt').write_text('available')
    db.session.add(WorkerTaskModel(task_id='shared', function_name='batch_process_inbox_task',
        time_enqueued=datetime.now(), origin='default', status='queued',
        status_details={'user_id': '2', 'inbox_key': str(inbox).casefold(),
                        'items_to_archived': {'reserved.txt': {'archived': False}}}))
    db.session.commit()
    client = app.test_client()
    login(client)
    response = client.get('/batch_process_inbox')
    assert response.status_code == 200
    assert b'reserved.txt' not in response.data
    assert b'available.txt' in response.data


def test_failure_from_old_file_is_not_shown_for_replacement(app, tmp_path):
    path = tmp_path / 'inbox' / 'reader' / 'report.txt'
    path.write_text('original')
    stat = path.stat()
    record('done', 'finished', 1, {'report.txt': {'archived': False, 'error': 'Old failure',
                                                   'identity': [stat.st_size, stat.st_mtime_ns]}})
    client = app.test_client()
    login(client)
    assert b'Old failure' in client.get('/batch_process_inbox').data
    path.write_text('replacement with different size')
    response = client.get('/batch_process_inbox')
    assert b'report.txt' in response.data
    assert b'Old failure' not in response.data


def test_invalid_destination_records_each_item_without_aborting_batch(app, tmp_path, monkeypatch):
    from archives_application import utils
    from archives_application.archiver import archiver_tasks
    inbox = tmp_path / 'inbox' / 'reader'
    for name in ('one.txt', 'two.txt'):
        (inbox / name).write_text(name)
    record('job', 'queued', 1, {name: {'archived': False} for name in ('one.txt', 'two.txt')})
    monkeypatch.setattr(archiver_tasks, 'app', app)
    def bad_path(**kwargs):
        raise ValueError('Invalid destination')
    monkeypatch.setattr(utils.FlaskAppUtils, 'user_path_to_app_path', bad_path)
    result = archiver_tasks.batch_process_inbox_task(
        user_id=1, inbox_path=str(inbox), notes='', items_to_archive=['one.txt', 'two.txt'],
        project_number='1234-001', destination_dir='A - General',
        destination_path='bad path', queue_id='job')
    assert WorkerTaskModel.query.filter_by(task_id='job').one().status == 'finished'
    assert all(item['error'] == 'Invalid destination' for item in result['items_to_archived'].values())


def test_batch_lookup_refreshes_after_reservation(app, tmp_path):
    from archives_application.archiver.routes import inbox_batch_results
    inbox = str(tmp_path / 'inbox' / 'reader')
    with app.test_request_context():
        assert inbox_batch_results(1, inbox) == {}
        record('new', 'queued', 1, {'report.txt': {'archived': False}})
        assert inbox_batch_results(1, inbox) == {}
        assert inbox_batch_results(1, inbox, refresh=True)['report.txt']['task_status'] == 'queued'


def test_failed_copy_warns_if_destination_exists(app, tmp_path, monkeypatch):
    from archives_application import utils
    from archives_application.archiver import archiver_tasks
    from archives_application.archiver.archival_file import ArchivalFile
    inbox = tmp_path / 'inbox' / 'reader'
    (inbox / 'report.txt').write_text('source')
    destination = tmp_path / 'destination'
    destination.mkdir()
    (destination / 'report.txt').write_text('previous or partial copy')
    record('job', 'queued', 1, {'report.txt': {'archived': False}})
    monkeypatch.setattr(archiver_tasks, 'app', app)
    monkeypatch.setattr(utils.FlaskAppUtils, 'user_path_to_app_path', lambda **kwargs: str(destination))
    monkeypatch.setattr(ArchivalFile, 'archive_in_destination', lambda self: (False, OSError('Write failed')))
    result = archiver_tasks.batch_process_inbox_task(
        user_id=1, inbox_path=str(inbox), notes='', items_to_archive=['report.txt'],
        project_number='1234-001', destination_dir='A - General',
        destination_path='destination', queue_id='job')
    assert 'check it before retrying' in result['items_to_archived']['report.txt']['error']


def test_general_inbox_does_not_replace_hidden_batch_file(app, tmp_path):
    inbox = tmp_path / 'inbox'
    hidden = inbox / 'reader' / 'report.txt'
    general = inbox / 'report.txt'
    hidden.write_text('queued file')
    general.write_text('different general inbox file')
    record('running', 'started', 1, {'report.txt': {'archived': False}})
    client = app.test_client()
    login(client)
    client.get('/inbox_item')
    assert hidden.read_text() == 'queued file'
    assert general.read_text() == 'different general inbox file'
