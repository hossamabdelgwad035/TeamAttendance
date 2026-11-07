import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine
from app import create_app


@pytest.fixture
def app(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)

    def forbid_connection(*args, **kwargs):
        pytest.fail("Homepage and health must not connect to a database")

    event.listen(Engine, "do_connect", forbid_connection)
    try:
        yield create_app({
            "TESTING": True,
            "SECRET_KEY": "isolated-test-key",
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "SQLALCHEMY_TRACK_MODIFICATIONS": False,
        })
    finally:
        event.remove(Engine, "do_connect", forbid_connection)


def test_homepage(app):
    response = app.test_client().get("/")
    assert response.status_code == 200
    assert 'حضور الفريق' in response.get_data(as_text=True)
    assert '<html lang="ar" dir="rtl">' in response.get_data(as_text=True)
    assert b"bootstrap@5" in response.data


def test_health(app):
    response = app.test_client().get("/health")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


def test_missing_secret_fails_safely():
    with pytest.raises(RuntimeError, match="SECRET_KEY is required"):
        create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
