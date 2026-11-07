"""Authentication requests use real forms/hashes and mocked existing persistence."""
from datetime import timedelta
import re
import time
import uuid

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.security import generate_password_hash

from app import create_app
from app.auth import INVALID_LOGIN, safe_next, store
from app.models import LoginHistory, User
from app.permissions import can_decide_leave_or_balance, require_record_access, roles_required

PASSWORD = "offline-test-password"
NEW_PASSWORD = "new-offline-password"


@pytest.fixture(scope="module")
def password_hash():
    return generate_password_hash(PASSWORD)


@pytest.fixture
def setup(monkeypatch, password_hash):
    def forbid_connection(*args, **kwargs):
        pytest.fail("Authentication tests must not connect to a database")

    event.listen(Engine, "do_connect", forbid_connection)
    users = [User(id=uuid.uuid4(), role=role, status="active", display_name="مستخدم تجريبي",
                  email_normalized=role + "@example.invalid", password_hash=password_hash,
                  session_version=1, must_change_password=False)
             for role in ("employee", "team_leader", "director")]
    history = []
    commits = []
    monkeypatch.setattr(store, "get_user", lambda key: next((u for u in users if str(u.id) == str(key)), None))
    monkeypatch.setattr(store, "find_user", lambda email: next((u for u in users if u.email_normalized == email), None))
    monkeypatch.setattr(store, "lock_user", lambda key: next((u for u in users if u.id == key), None))
    monkeypatch.setattr(store.db.session, "add", history.append)
    monkeypatch.setattr(store.db.session, "commit", lambda: commits.append(True))
    monkeypatch.setattr(store.db.session, "rollback", lambda: None)
    from app.leave import finance_store, store as leaves
    from app.attendance import store as calendar
    monkeypatch.setattr(finance_store, "years", lambda: [])
    monkeypatch.setattr(finance_store, "participants", lambda: users)
    monkeypatch.setattr(finance_store, "accounts", lambda: [])
    monkeypatch.setattr(leaves, "types", lambda: [])
    monkeypatch.setattr(calendar, "rule", lambda day: None)
    app = create_app({"TESTING": True, "SECRET_KEY": "isolated-auth-test-key",
                      "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                      "SQLALCHEMY_TRACK_MODIFICATIONS": False})

    @app.get("/test/leader")
    @roles_required("team_leader")
    def leader():
        return "allowed"

    @app.get("/test/records/<owner_id>")
    @roles_required("employee", "team_leader", "director")
    def record(owner_id):
        require_record_access(owner_id)
        return "allowed"

    @app.post("/test/records/<owner_id>")
    @roles_required("employee", "team_leader", "director")
    def write_record(owner_id):
        require_record_access(owner_id, write=True)
        return "allowed"

    try:
        yield app, users, history, commits
    finally:
        event.remove(Engine, "do_connect", forbid_connection)


def csrf(client, path="/auth/login"):
    page = client.get(path)
    token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page.get_data(as_text=True))
    assert token, page.status_code
    return token.group(1)


def login(client, user, password=PASSWORD, next_path=""):
    return client.post("/auth/login" + next_path, data={
        "email": user.email_normalized, "password": password, "csrf_token": csrf(client),
    })


@pytest.mark.parametrize("role_index", [0, 1, 2])
def test_valid_login_rtl_landing_and_cookie_security(setup, role_index):
    app, users, history, commits = setup
    client = app.test_client()
    with client.session_transaction() as session:
        session["old_authenticated_data"] = "discard-me"
    response = login(client, users[role_index])
    assert response.status_code == 302 and response.location == "/auth/"
    assert response.headers["Cache-Control"] == "no-store"
    assert "HttpOnly" in response.headers["Set-Cookie"]
    assert "SameSite=Lax" in response.headers["Set-Cookie"]
    with client.session_transaction() as session:
        assert "old_authenticated_data" not in session
        assert session["session_version"] == 1
        assert session["_user_id"] == str(users[role_index].id)
        assert PASSWORD not in str(dict(session))
    page = client.get("/auth/").get_data(as_text=True)
    assert 'lang="ar" dir="rtl"' in page
    assert "bootstrap.rtl.min.css" in page
    assert "تسجيل الخروج" in page
    assert history[-1].success is True
    assert commits


@pytest.mark.parametrize("status", ["active", "invited", "disabled", "deleted", "anonymized"])
def test_invalid_or_inactive_credentials_have_same_error(setup, status):
    app, users, history, _ = setup
    user = users[0]
    user.status = status
    client = app.test_client()
    response = login(client, user, "wrong-password" if status == "active" else PASSWORD)
    assert response.status_code == 200
    with app.test_request_context():
        assert str(INVALID_LOGIN) in response.get_data(as_text=True)
    assert history[-1].success is False
    assert history[-1].failure_code == "INVALID_CREDENTIALS"
    with client.session_transaction() as session:
        assert "_user_id" not in session


def test_unknown_account_and_history_metadata(setup):
    app, users, history, _ = setup
    client = app.test_client()
    response = client.post("/auth/login", data={"email": "unknown@example.invalid",
        "password": PASSWORD, "csrf_token": csrf(client)},
        headers={"User-Agent": "Offline test browser", "X-Forwarded-For": "192.0.2.99"})
    with app.test_request_context():
        assert str(INVALID_LOGIN) in response.get_data(as_text=True)
    row = history[-1]
    assert row.user_id is None and row.success is False
    assert row.device_browser == "Offline test browser"
    assert row.ip_address == "127.0.0.1"
    assert row.created_at is None and row.expires_at is None
    assert "30 days" in str(LoginHistory.__table__.c.expires_at.server_default.arg)
    assert LoginHistory.__table__.c.created_at.server_default is not None
    assert isinstance(row.request_id, uuid.UUID)
    assert PASSWORD not in repr(row.__dict__)
    assert "password_hash" not in row.__dict__


def test_password_hashing(setup):
    user = setup[1][0]
    user.set_password(NEW_PASSWORD)
    assert user.password_hash != NEW_PASSWORD
    assert user.check_password(NEW_PASSWORD)
    assert not user.check_password(PASSWORD)
    user.password_hash = None
    assert not user.check_password(NEW_PASSWORD)
    user.password_hash = "unsupported-method$salt$invalid"
    assert not user.check_password(NEW_PASSWORD)


def test_csrf_login_logout_and_change_password(setup):
    app, users, _, _ = setup
    client = app.test_client()
    assert client.post("/auth/login", data={"email": users[0].email_normalized, "password": PASSWORD}).status_code == 400
    assert client.post("/auth/login", data={"email": users[0].email_normalized,
        "password": PASSWORD, "csrf_token": "invalid-token"}).status_code == 400
    login(client, users[0])
    assert client.post("/auth/logout").status_code == 400
    assert client.post("/auth/change-password", data={"new_password": NEW_PASSWORD}).status_code == 400
    assert client.get("/auth/").status_code == 200


def test_logout_is_post_only_and_current_browser_only(setup):
    app, users, history, _ = setup
    first, second = app.test_client(), app.test_client()
    login(first, users[0])
    login(second, users[0])
    assert first.get("/auth/logout").status_code == 405
    assert first.post("/auth/logout", data={"csrf_token": csrf(first, "/auth/")}).status_code == 302
    assert first.get("/auth/").status_code == 302
    assert second.get("/auth/").status_code == 200
    assert users[0].session_version == 1
    assert history[-1].event_type == "logout"


@pytest.mark.parametrize("last_activity", [None, "invalid", float("inf"), -1, "expired", "future"])
def test_session_inactivity_validation(setup, last_activity):
    app, users, _, _ = setup
    client = app.test_client()
    login(client, users[0])
    if last_activity == "expired":
        last_activity = time.time() - 8 * 3600 - 1
    elif last_activity == "future":
        last_activity = time.time() + 100
    with client.session_transaction() as session:
        session["last_activity"] = last_activity
    assert client.get("/auth/").status_code == 302
    with client.session_transaction() as session:
        assert "_user_id" not in session


def test_activity_refresh_and_eight_hour_limit(setup):
    app, users, _, _ = setup
    assert app.permanent_session_lifetime == timedelta(hours=8)
    client = app.test_client()
    login(client, users[0])
    old = time.time() - 100
    with client.session_transaction() as session:
        session["last_activity"] = old
    assert client.get("/auth/").status_code == 200
    with client.session_transaction() as session:
        assert session["last_activity"] > old


@pytest.mark.parametrize("change", ["version", "disabled", "deleted", "invalid_role", "missing"])
def test_changed_account_invalidates_session(setup, change):
    app, users, _, _ = setup
    client = app.test_client()
    user = users[0]
    login(client, user)
    if change == "version":
        user.session_version += 1
    elif change == "invalid_role":
        user.role = "unapproved"
    elif change == "missing":
        users.remove(user)
    else:
        user.status = change
    assert client.get("/auth/").status_code == 302
    with client.session_transaction() as session:
        assert "_user_id" not in session


def test_mandatory_change_revokes_other_sessions(setup):
    app, users, history, _ = setup
    user = users[0]
    first, second = app.test_client(), app.test_client()
    login(second, user)
    user.must_change_password = True
    assert login(first, user).location == "/auth/change-password"
    assert first.get("/auth/").location == "/auth/change-password"
    assert first.get("/").location == "/auth/change-password"
    token = csrf(first, "/auth/change-password")
    response = first.post("/auth/change-password", data={"csrf_token": token,
        "current_password": PASSWORD, "new_password": NEW_PASSWORD, "confirm_password": NEW_PASSWORD})
    assert response.location == "/auth/"
    assert not user.must_change_password and user.session_version == 2
    assert user.check_password(NEW_PASSWORD) and not user.check_password(PASSWORD)
    assert user.password_changed_at.tzinfo is not None
    assert first.get("/auth/").status_code == 200
    assert second.get("/auth/").status_code == 302
    assert history[-1].event_type == "session_revoked"


@pytest.mark.parametrize("current,new,confirm", [
    ("wrong", NEW_PASSWORD, NEW_PASSWORD), (PASSWORD, "short", "short"),
    (PASSWORD, NEW_PASSWORD, "different"), (PASSWORD, PASSWORD, PASSWORD),
])
def test_password_change_requires_current_password_and_valid_confirmation(setup, current, new, confirm):
    app, users, _, _ = setup
    client = app.test_client()
    login(client, users[0])
    response = client.post("/auth/change-password", data={"csrf_token": csrf(client, "/auth/change-password"),
        "current_password": current, "new_password": new, "confirm_password": confirm})
    assert response.status_code == 200
    assert users[0].session_version == 1 and users[0].check_password(PASSWORD)


@pytest.mark.parametrize("target", ["https://example.invalid", "//example.invalid", "/\\example.invalid",
                                    "javascript:alert(1)", "/\n/example.invalid", "///example.invalid"])
def test_open_redirect_rejected(setup, target):
    app, users, _, _ = setup
    client = app.test_client()
    from urllib.parse import urlencode
    assert login(client, users[0], next_path="?" + urlencode({"next": target})).location == "/auth/"
    assert safe_next(target) is None


def test_safe_internal_redirect(setup):
    app, users, _, _ = setup
    assert login(app.test_client(), users[0], next_path="?next=/auth/change-password").location == "/auth/change-password"


@pytest.mark.parametrize("index,expected", [(0, 403), (1, 200), (2, 403)])
def test_role_restrictions(setup, index, expected):
    app, users, _, _ = setup
    client = app.test_client()
    assert client.get("/test/leader").status_code == 302
    login(client, users[index])
    assert client.get("/test/leader").status_code == expected


@pytest.mark.parametrize("index,read_other,write_other", [(0, 403, 403), (1, 200, 200), (2, 200, 403)])
def test_ownership_and_director_read_only(setup, index, read_other, write_other):
    app, users, _, _ = setup
    client = app.test_client()
    login(client, users[index])
    other = str(uuid.uuid4())
    assert client.get("/test/records/" + other).status_code == read_other
    token = csrf(client, "/auth/")
    assert client.post("/test/records/" + other, data={"csrf_token": token}).status_code == write_other
    assert client.get("/test/records/" + str(users[index].id)).status_code == 200


def test_decision_exceptions_and_no_self_approval(setup):
    employee, leader, director = setup[1]
    assert can_decide_leave_or_balance(leader, employee)
    assert can_decide_leave_or_balance(director, leader)
    assert not can_decide_leave_or_balance(director, employee)
    assert not can_decide_leave_or_balance(leader, leader)
    assert not can_decide_leave_or_balance(employee, employee)
    with pytest.raises(ValueError):
        roles_required("admin")


def test_database_failure_is_sanitized_and_no_session_created(setup, monkeypatch):
    app, users, _, _ = setup
    client = app.test_client()
    def fail():
        raise SQLAlchemyError("private-database-error-sentinel")
    monkeypatch.setattr(store, "commit", fail)
    response = login(client, users[0])
    assert response.status_code == 503
    assert "private-database-error-sentinel" not in response.get_data(as_text=True)
    with client.session_transaction() as session:
        assert "_user_id" not in session


def test_failures_do_not_lock_account_and_email_is_normalized(setup):
    app, users, history, _ = setup
    client = app.test_client()
    for _ in range(3):
        login(client, users[0], "incorrect")
    assert users[0].status == "active" and users[0].session_version == 1
    response = client.post("/auth/login", data={"csrf_token": csrf(client),
        "email": "  " + users[0].email_normalized.upper() + "  ", "password": PASSWORD})
    assert response.location == "/auth/"
    assert [row.success for row in history] == [False, False, False, True]


def test_mandatory_change_still_allows_secure_logout(setup):
    app, users, _, _ = setup
    users[0].must_change_password = True
    client = app.test_client()
    login(client, users[0])
    token = csrf(client, "/auth/change-password")
    assert client.post("/auth/logout", data={"csrf_token": token}).location == "/auth/login"
    with client.session_transaction() as session:
        assert "_user_id" not in session


def test_normal_password_change_invalidates_other_browser(setup):
    app, users, _, _ = setup
    first, second = app.test_client(), app.test_client()
    login(first, users[0])
    login(second, users[0])
    response = first.post("/auth/change-password", data={
        "csrf_token": csrf(first, "/auth/change-password"), "current_password": PASSWORD,
        "new_password": NEW_PASSWORD, "confirm_password": NEW_PASSWORD})
    assert response.location == "/auth/"
    assert second.get("/auth/").status_code == 302


def test_password_change_rechecks_version_under_lock(setup, monkeypatch):
    app, users, _, _ = setup
    client = app.test_client()
    login(client, users[0])
    token = csrf(client, "/auth/change-password")

    def changed_during_request(key):
        users[0].session_version += 1
        return users[0]

    monkeypatch.setattr(store, "lock_user", changed_during_request)
    response = client.post("/auth/change-password", data={"csrf_token": token,
        "current_password": PASSWORD, "new_password": NEW_PASSWORD, "confirm_password": NEW_PASSWORD})
    assert response.status_code == 403
    assert users[0].check_password(PASSWORD)


def test_unsafe_session_id_fails_without_database_access():
    assert store.get_user("not-a-uuid") is None


def test_missing_password_change_fields_render_arabic_errors(setup):
    app, users, _, _ = setup
    client = app.test_client()
    login(client, users[0])
    response = client.post("/auth/change-password", data={"csrf_token": csrf(client, "/auth/change-password")})
    assert response.status_code == 200
    assert "هذا الحقل مطلوب." in response.get_data(as_text=True)


def test_logout_stays_local_even_when_history_commit_fails(setup, monkeypatch):
    app, users, _, _ = setup
    client = app.test_client()
    login(client, users[0])
    token = csrf(client, "/auth/")

    def fail():
        raise SQLAlchemyError("private-history-error-sentinel")

    monkeypatch.setattr(store, "commit", fail)
    response = client.post("/auth/logout", data={"csrf_token": token})
    assert response.status_code == 503
    assert "private-history-error-sentinel" not in response.get_data(as_text=True)
    with client.session_transaction() as session:
        assert "_user_id" not in session
