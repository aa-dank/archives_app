"""Inbox preview isolation and migration of obsolete session data."""

import re
from pathlib import Path

import fitz
import pytest
from PIL import Image

from archives_application import db, utils
from archives_application.archiver import routes
from archives_application.models import UserModel, WorkerTaskModel


@pytest.fixture
def app(make_app, tmp_path, monkeypatch):
    inbox = tmp_path / 'inbox'
    (inbox / 'reader').mkdir(parents=True)
    previews = tmp_path / 'previews'
    previews.mkdir()
    app = make_app(TESTING=True, WTF_CSRF_ENABLED=False,
                   ARCHIVIST_INBOX_LOCATION=str(inbox), DIRECTORY_CHOICES=['A - General'])
    monkeypatch.setattr(utils.FlaskAppUtils, 'create_temp_filepath', lambda: str(previews))
    monkeypatch.setattr(routes, 'find_indexed_file_by_path', lambda path: None)
    with app.app_context():
        UserModel.__table__.create(db.engine)
        WorkerTaskModel.__table__.create(db.engine)
        db.session.add(UserModel(id=1, email='reader@example.org', active=True, roles='ARCHIVIST'))
        db.session.commit()
        yield app
        db.session.remove()
        db.engine.dispose()


def make_source(path, extension, color):
    if extension == 'pdf':
        document = fitz.open()
        page = document.new_page(width=50, height=50)
        page.draw_rect(page.rect, color=color, fill=color)
        document.save(path)
        document.close()
    else:
        pixel = tuple(int(channel * 255) for channel in color)
        Image.new('RGB', (20, 20), pixel).save(path)


@pytest.mark.parametrize('extension', ['pdf', 'tif', 'png', 'jpg'])
def test_same_named_sources_create_distinct_previews(app, tmp_path, extension):
    first = tmp_path / 'one' / f'report.{extension}'
    second = tmp_path / 'two' / f'report.{extension}'
    first.parent.mkdir()
    second.parent.mkdir()
    make_source(first, extension, (1, 0, 0))
    make_source(second, extension, (0, 0, 1))
    with app.app_context():
        preview1 = Path(routes.create_inbox_preview(str(first), extension))
        original_bytes = preview1.read_bytes()
        preview2 = Path(routes.create_inbox_preview(str(second), extension))
    assert preview1 != preview2
    assert preview1.read_bytes() == original_bytes
    assert preview1.read_bytes() != preview2.read_bytes()
    assert 'report' not in preview1.name


def test_failed_generation_removes_reserved_file(app, tmp_path):
    broken = tmp_path / 'broken.pdf'
    broken.write_bytes(b'not a PDF')
    with app.app_context(), pytest.raises(Exception):
        routes.create_inbox_preview(str(broken), 'pdf')
    assert list((tmp_path / 'previews').iterdir()) == []


def test_preview_reservation_does_not_overwrite_existing_file(app, tmp_path, monkeypatch):
    source = tmp_path / 'source.png'
    make_source(source, 'png', (1, 0, 0))
    existing = tmp_path / 'previews' / 'inbox_preview_collision.png'
    existing.write_bytes(b'existing preview')
    tokens = iter(['collision', 'new'])
    monkeypatch.setattr(routes.secrets, 'token_hex', lambda size: next(tokens))
    with app.app_context():
        result = Path(routes.create_inbox_preview(str(source), 'png'))
    assert existing.read_bytes() == b'existing preview'
    assert result.name == 'inbox_preview_new.png'


def test_legacy_paths_are_removed_and_inbox_does_not_add_them(app, tmp_path):
    source = tmp_path / 'inbox' / 'reader' / 'report.png'
    make_source(source, 'png', (1, 0, 0))
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = '1'
        session['_fresh'] = True
        session['reader@example.org'] = {
            'temporary files': ['/static/temp_files/old.png'],
            'files_enqueued_in_batch': ['other.pdf'],
            'inbox_form_data': {'notes': 'keep me'},
        }
    response = client.get('/inbox_item')
    assert response.status_code == 200
    assert re.search(rb'/static/temp_files/inbox_preview_[a-f0-9]{48}\.png', response.data)
    with client.session_transaction() as session:
        user_data = session['reader@example.org']
        assert 'temporary files' not in user_data
        assert user_data['files_enqueued_in_batch'] == ['other.pdf']
        assert user_data['inbox_form_data'] == {'notes': 'keep me'}
    assert client.get('/inbox_item').status_code == 200
    with client.session_transaction() as session:
        assert 'temporary files' not in session['reader@example.org']
    assert len(list((tmp_path / 'previews').iterdir())) == 2


def test_legacy_paths_are_removed_on_other_pages_and_logout(app):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = '1'
        session['_fresh'] = True
        session['reader@example.org'] = {'temporary files': ['old'], 'notes': 'keep'}
    assert client.get('/home').status_code == 200
    with client.session_transaction() as session:
        assert session['reader@example.org'] == {'notes': 'keep'}
    assert client.get('/logout').status_code == 302
    with client.session_transaction() as session:
        assert 'reader@example.org' not in session
