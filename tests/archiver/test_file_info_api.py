from types import SimpleNamespace

import flask
import pytest

from archives_application.archiver import file_info
from archives_application.archiver import routes


def test_file_info_api_selector_requires_exactly_one_selector():
    app = flask.Flask(__name__)

    with app.test_request_context("/api/files?file_hash=abc"):
        assert routes._file_info_api_selector() == ("file_hash", "abc")

    with app.test_request_context("/api/files?file_hash=abc&user_path=C%3A%5CRecords%5Ca.txt"):
        with pytest.raises(file_info.FileInfoAPIValidationError):
            routes._file_info_api_selector()


def test_file_info_api_boolean_parameters_are_case_insensitive_and_strict():
    app = flask.Flask(__name__)

    with app.test_request_context("/api/files?file_hash=abc&include_text=TRUE"):
        assert routes._file_info_api_boolean_parameter("include_text") is True
        assert routes._file_info_api_boolean_parameter("include_user_paths") is False

    with app.test_request_context("/api/files?file_hash=abc&include_text=yes"):
        with pytest.raises(file_info.FileInfoAPIValidationError):
            routes._file_info_api_boolean_parameter("include_text")


def test_user_path_relative_location_rejects_traversal_and_normalizes_directory():
    app = SimpleNamespace(config={"USER_ARCHIVES_LOCATION": r"\\fileserver\Records"})

    assert file_info._relative_location_from_user_path(
        r"\\fileserver\Records\Projects\P1\Report.pdf",
        app.config["USER_ARCHIVES_LOCATION"],
    ) == ("Projects/P1", "Report.pdf")

    with pytest.raises(file_info.FileInfoAPIValidationError):
        file_info._relative_location_from_user_path(
            r"\\fileserver\Records\Projects\..\outside.pdf",
            app.config["USER_ARCHIVES_LOCATION"],
        )


def test_api_file_info_serializes_complete_paths_dates_and_optional_source_text(monkeypatch):
    metadata = {
        "file_hash": "abc",
        "size_bytes": 42,
        "extension": "pdf",
        "text_length": 12,
        "text_updated_at": None,
        "has_chunks": True,
        "failure_stage": None,
    }
    locations = [
        {
            "location_id": 7,
            "file_server_directories": "Projects/P1",
            "filename": "Report.pdf",
            "existence_confirmed": None,
            "hash_confirmed": None,
            "user_path": r"\\fileserver\Records\Projects\P1\Report.pdf",
        }
    ]
    monkeypatch.setattr(
        file_info,
        "_fetch_file_and_locations",
        lambda **kwargs: (metadata, locations),
    )
    monkeypatch.setattr(
        file_info,
        "_fetch_date_mentions",
        lambda file_hash: [{"mention_date": SimpleNamespace(isoformat=lambda: "2020-04-15"), "mentions_count": 2}],
    )
    monkeypatch.setattr(file_info, "_fetch_source_text", lambda file_hash: "complete text")

    api_data = file_info.get_file_info_api(
        file_hash="abc",
        app=SimpleNamespace(),
        include_text=True,
        include_user_paths=False,
    )

    assert api_data["locations"] == [
        {
            "location_id": 7,
            "filename": "Report.pdf",
            "existence_confirmed": None,
            "hash_confirmed": None,
            "database_path": "Projects/P1/Report.pdf",
        }
    ]
    assert api_data["detected_dates"] == [{"date": "2020-04-15", "occurrences": 2}]
    assert api_data["source_text"] == "complete text"


def test_file_info_api_route_returns_private_json(monkeypatch):
    app = flask.Flask(__name__)
    app.register_blueprint(routes.archiver)
    monkeypatch.setattr(
        routes.utils.FlaskAppUtils,
        "authenticate_active_api_user",
        lambda: object(),
    )
    monkeypatch.setattr(
        routes.file_info_service,
        "get_file_info_api",
        lambda **kwargs: {"file_hash": "abc", "locations": []},
    )

    response = app.test_client().get("/api/file_info?file_hash=abc")

    assert response.status_code == 200
    assert response.get_json() == {"file_hash": "abc", "locations": []}
    assert response.headers["Cache-Control"] == "private, no-store"
