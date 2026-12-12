import pytest

from archives_application import create_app


class BaseConfig:
    SECRET_KEY = "test-only"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    GOOGLE_CLIENT_ID = "test-client"
    KEY_VALUE_STORE_URL = "redis://localhost:6379/0"


@pytest.fixture(scope="session")
def make_app():
    """Share the builder across fixture scopes. Each call creates a new app."""
    def build(**overrides):
        return create_app(type("Config", (BaseConfig,), overrides))

    return build


@pytest.fixture
def client(app):
    return app.test_client()
