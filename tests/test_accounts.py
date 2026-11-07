"""Account workflows with real models/forms and an isolated in-memory repository."""
import json
import re
import time
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine
from werkzeug.security import generate_password_hash

from app import create_app
from app.accounts import services, store
from app.auth import store as auth_store
from app.models import AuditLog, RoleChangeRequest, User

PASSWORD = "offline-initial-password"
REAL_LIST_EMPLOYEES = store.list_employees
REAL_LOCK_LEADER = store.lock_leader
REAL_LOCK_REQUEST = store.lock_request


@pytest.fixture(scope="module")
def password_hash():
    return generate_password_hash(PASSWORD)


@pytest.fixture
def system(monkeypatch, password_hash):
    def forbid_connection(*args, **kwargs):
        pytest.fail("Account tests must not connect to a database")

    event.listen(Engine, "do_connect", forbid_connection)
    users = [User(id=uuid.uuid4(), display_name=name, email_normalized=role + "@example.invalid",
                  password_hash=password_hash, role=role, status="active", session_version=1,
                  must_change_password=False)
             for role, name in [("team_leader", "قائد الفريق"), ("director", "المدير"), ("employee", "الموظف الأول")]]
    changes, audits, commits, flushes, rollbacks = [], [], [], [], []

    def get_user(key):
        return next((user for user in users if str(user.id) == str(key)), None)

    def leader():
        active = [user for user in users if user.role == "team_leader" and user.status == "active"]
        assert len(active) <= 1
        return active[0] if active else None

    def add(entity):
        if isinstance(entity, User):
            users.append(entity)
        elif isinstance(entity, RoleChangeRequest):
            entity.target_user = get_user(entity.target_user_id)
            entity.requested_by = get_user(entity.requested_by_id)
            changes.append(entity)
        elif isinstance(entity, AuditLog):
            audits.append(entity)
        else:
            pytest.fail("Unexpected model")

    def commit():
        assert sum(user.role == "team_leader" and user.status == "active" for user in users) == 1
        commits.append(True)

    def list_employees(page, query):
        matching = sorted((user for user in users if user.role == "employee"
                           and user.status in store.MANAGEABLE_STATUSES
                           and (query.lower() in user.display_name.lower()
                                or query.lower() in user.email_normalized.lower())), key=lambda u: (u.display_name, str(u.id)))
        return matching[(page-1)*20:page*20], len(matching)

    monkeypatch.setattr(auth_store, "get_user", get_user)
    monkeypatch.setattr(store, "lock_user", get_user)
    monkeypatch.setattr(store, "lock_leader", leader)
    monkeypatch.setattr(store, "get_leader", leader)
    monkeypatch.setattr(store, "email_exists", lambda email, excluding=None: any(
        user.email_normalized == email and user.id != excluding for user in users))
    monkeypatch.setattr(store, "pending_for", lambda key: any(
        change.target_user_id == key and change.status == "pending" for change in changes))
    monkeypatch.setattr(store, "lock_request", lambda key: next((change for change in changes if change.id == key), None))
    monkeypatch.setattr(store, "pending_requests", lambda: [change for change in changes if change.status == "pending"])
    monkeypatch.setattr(store, "candidates", lambda: [user for user in users if user.role == "employee" and user.status == "active"])
    monkeypatch.setattr(store, "list_employees", list_employees)
    monkeypatch.setattr(store, "add", add)
    monkeypatch.setattr(store, "flush", lambda: flushes.append(sum(
        user.role == "team_leader" and user.status == "active" for user in users)))
    monkeypatch.setattr(store, "commit", commit)
    monkeypatch.setattr(store, "rollback", lambda: rollbacks.append(True))
    monkeypatch.setattr(store.db.session, "rollback", lambda: rollbacks.append(True))
    app = create_app({"TESTING": True, "SECRET_KEY": "isolated-account-test-key",
                      "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                      "SQLALCHEMY_TRACK_MODIFICATIONS": False})
    try:
        yield SimpleNamespace(app=app, users=users, changes=changes, audits=audits,
                              commits=commits, flushes=flushes, rollbacks=rollbacks, add=add)
    finally:
        event.remove(Engine, "do_connect", forbid_connection)


def client_for(system, user):
    client = system.app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["session_version"] = user.session_version
        session["last_activity"] = time.time()
    return client


def post(client, path, data=None):
    response = client.get(path)
    assert response.status_code == 200
    hidden = dict(re.findall(r'name="([^"]+)"[^>]*type="hidden"[^>]*value="([^"]*)"', response.get_data(as_text=True)))
    if "csrf_token" not in hidden:
        token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', response.get_data(as_text=True))
        assert token
        hidden["csrf_token"] = token.group(1)
    return client.post(path, data={**hidden, "reason": "سبب تجريبي موثق", "confirm": "y", **(data or {})})


def profile_data():
    return {"display_name": "موظف جديد", "email": "NEW@EXAMPLE.INVALID",
            "password": PASSWORD, "password_confirmation": PASSWORD}


def test_create_employee_hashes_password_and_audits(system):
    leader = system.users[0]
    response = post(client_for(system, leader), "/accounts/create", profile_data())
    assert response.status_code == 302
    user = system.users[-1]
    assert user.role == "employee" and user.status == "invited"
    assert user.email_normalized == "new@example.invalid"
    assert user.password_hash != PASSWORD and user.check_password(PASSWORD)
    assert user.must_change_password and user.created_by_id == leader.id
    audit = system.audits[-1]
    assert audit.action == "account_created" and audit.actor_id == leader.id
    assert audit.old_values is None and audit.new_values["role"] == "employee"
    assert audit.reason and audit.operation_id and audit.request_id
    assert "password" not in json.dumps(audit.new_values)


@pytest.mark.parametrize("patch", [
    {"display_name": " "}, {"display_name": "x"}, {"email": "invalid"},
    {"email": "a@x..com"}, {"email": ".a@example.com"}, {"email": "a..b@example.com"},
    {"password": "short", "password_confirmation": "short"}, {"password_confirmation": "wrong"},
    {"confirm": ""}, {"reason": " "},
])
def test_create_validation(system, patch):
    client = client_for(system, system.users[0])
    response = post(client, "/accounts/create", {**profile_data(), **patch})
    assert response.status_code == 422
    assert len(system.users) == 3 and not system.commits


def test_duplicate_email_rejected(system):
    response = post(client_for(system, system.users[0]), "/accounts/create",
                    {**profile_data(), "email": system.users[2].email_normalized.upper()})
    assert response.status_code == 409 and not system.commits


def test_edit_only_profile_fields_and_audit(system):
    user = system.users[2]
    response = post(client_for(system, system.users[0]), f"/accounts/{user.id}/edit",
                    {"display_name": "اسم معدل", "email": "updated@example.invalid"})
    assert response.status_code == 302
    assert user.display_name == "اسم معدل" and user.email_normalized == "updated@example.invalid"
    assert user.role == "employee" and user.session_version == 1
    assert system.audits[-1].old_values["display_name"] == "الموظف الأول"
    assert system.audits[-1].new_values["display_name"] == "اسم معدل"


@pytest.mark.parametrize("field,value", [("role", "director"), ("status", "active"),
    ("session_version", "999"), ("password_hash", "injected"), ("must_change_password", "false")])
def test_protected_fields_cannot_be_posted(system, field, value):
    user = system.users[2]
    response = post(client_for(system, system.users[0]), f"/accounts/{user.id}/edit",
                    {"display_name": "اسم معدل", "email": "updated@example.invalid", field: value})
    assert response.status_code == 400
    assert user.role == "employee" and user.session_version == 1 and not system.commits


def test_deactivation_revokes_old_session_and_activation_does_not_revive_it(system):
    leader, _, employee = system.users
    employee_client = client_for(system, employee)
    untouched_old_client = client_for(system, employee)
    leader_client = client_for(system, leader)
    path = f"/accounts/{employee.id}/deactivate"
    assert leader_client.get(path).status_code == 200 and employee.status == "active"
    assert post(leader_client, path).status_code == 302
    assert employee.status == "disabled" and employee.session_version == 2
    assert system.audits[-1].action == "account_deactivated"
    assert employee_client.get("/auth/").status_code == 302
    assert post(leader_client, f"/accounts/{employee.id}/activate").status_code == 302
    assert employee.status == "active" and employee.session_version == 2
    assert employee_client.get("/auth/").status_code == 302
    assert system.audits[-1].action == "account_activated"
    assert untouched_old_client.get("/auth/").status_code == 302


@pytest.mark.parametrize("actor_index", [1, 2])
@pytest.mark.parametrize("path", ["/accounts/", "/accounts/create"])
def test_non_leader_cannot_manage_accounts(system, actor_index, path):
    client = client_for(system, system.users[actor_index])
    assert client.get(path).status_code == 403


@pytest.mark.parametrize("operation", ["edit", "activate", "deactivate", "role-request"])
def test_director_cannot_mutate_employee_accounts(system, operation):
    client = client_for(system, system.users[1])
    path = f"/accounts/{system.users[2].id}/{operation}"
    assert client.get(path).status_code == 403
    token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', client.get("/auth/").get_data(as_text=True)).group(1)
    assert client.post(path, data={"csrf_token": token, "confirm": "y", "reason": "سبب"}).status_code == 403
    assert not system.commits


@pytest.mark.parametrize("target_index", [0, 1])
def test_leader_cannot_edit_or_deactivate_non_employee(system, target_index):
    client = client_for(system, system.users[0])
    for operation in ("edit", "deactivate"):
        assert client.get(f"/accounts/{system.users[target_index].id}/{operation}").status_code == 403


@pytest.mark.parametrize("decision", ["approved", "rejected"])
def test_role_request_director_decision_and_audit(system, decision):
    leader, director, employee = system.users
    employee_client = client_for(system, employee)
    leader_client = client_for(system, leader)
    assert post(leader_client, f"/accounts/{employee.id}/role-request", {"new_role": "director"}).status_code == 302
    change = system.changes[-1]
    assert employee.role == "employee" and change.status == "pending"
    assert system.audits[-1].action == "role_change_requested"
    path = f"/accounts/role-requests/{change.id}"
    assert leader_client.get(path).status_code == 403
    assert post(client_for(system, director), path, {"decision": decision}).status_code == 302
    assert change.status == decision and change.reviewed_by_id == director.id and change.reviewed_at
    assert employee.role == ("director" if decision == "approved" else "employee")
    assert employee.session_version == (2 if decision == "approved" else 1)
    assert employee_client.get("/auth/").status_code == (302 if decision == "approved" else 200)
    assert system.audits[-1].action == "role_change_" + decision


def test_duplicate_pending_request_and_forbidden_leader_request(system):
    leader, director, employee = system.users
    client = client_for(system, leader)
    path = f"/accounts/{employee.id}/role-request"
    assert post(client, path, {"new_role": "team_leader"}).status_code == 422
    assert post(client, path, {"new_role": "director"}).status_code == 302
    assert post(client, path, {"new_role": "director"}).status_code == 409
    assert len(system.changes) == 1


def test_self_requested_role_change_cannot_be_approved(system):
    leader, director, employee = system.users
    change = RoleChangeRequest(id=uuid.uuid4(), target_user_id=employee.id, requested_by_id=director.id,
                              old_role="employee", new_role="director", status="pending", reason="سبب")
    system.add(change)
    with pytest.raises(services.AccountError) as caught:
        services.decide_role(director.id, 1, change.id, True, "سبب")
    assert caught.value.status == 403 and change.status == "pending"


def test_director_replaces_leader_atomically_and_invalidates_both_sessions(system):
    leader, director, employee = system.users
    old_client, new_client = client_for(system, leader), client_for(system, employee)
    response = post(client_for(system, director), "/accounts/replace-leader", {"candidate_id": str(employee.id)})
    assert response.status_code == 302
    assert leader.role == "employee" and employee.role == "team_leader"
    assert leader.session_version == employee.session_version == 2
    assert system.flushes == [0]
    assert sum(user.role == "team_leader" and user.status == "active" for user in system.users) == 1
    assert len(system.changes) == 2
    assert all(change.status == "approved" and change.requested_by_id == director.id
               and change.reviewed_by_id == director.id for change in system.changes)
    assert sum(audit.action == "team_leader_replaced" for audit in system.audits) == 2
    assert old_client.get("/auth/").status_code == new_client.get("/auth/").status_code == 302


@pytest.mark.parametrize("candidate_index", [0, 1])
def test_cannot_promote_existing_leader_or_director(system, candidate_index):
    leader, director, _ = system.users
    with pytest.raises(services.AccountError):
        services.replace_leader(director.id, 1, system.users[candidate_index].id, "سبب", leader.id)
    assert leader.role == "team_leader" and not system.flushes and not system.commits


def test_stale_leader_confirmation_is_rejected(system):
    leader, director, employee = system.users
    with pytest.raises(services.AccountError) as caught:
        services.replace_leader(director.id, 1, employee.id, "سبب", uuid.uuid4())
    assert caught.value.status == 409 and leader.role == "team_leader" and not system.commits


def test_only_director_can_replace_leader_or_review_requests(system):
    for user in (system.users[0], system.users[2]):
        client = client_for(system, user)
        assert client.get("/accounts/replace-leader").status_code == 403
        assert client.get("/accounts/role-requests").status_code == 403


def test_pagination_search_and_no_credential_exposure(system):
    for index in range(41):
        system.users.append(User(id=uuid.uuid4(), display_name=f"اختبار {index:02}", email_normalized=f"test{index}@example.invalid",
                                 role="employee", status="active", password_hash="private-hash-sentinel", session_version=1))
    client = client_for(system, system.users[0])
    page = client.get("/accounts/?page=2").get_data(as_text=True)
    assert page.count("/edit") == 20
    assert "private-hash-sentinel" not in page and "password_hash" not in page
    assert 'lang="ar" dir="rtl"' in page
    search = client.get("/accounts/?q=test40@example.invalid").get_data(as_text=True)
    assert search.count("/edit") == 1 and "اختبار 40" in search
    assert client.get("/accounts/?page=bad").status_code == 400
    assert client.get("/accounts/?page=0").status_code == 400


def test_state_changes_require_csrf_and_confirmation(system):
    client = client_for(system, system.users[0])
    employee = system.users[2]
    for path in ("/accounts/create", f"/accounts/{employee.id}/edit", f"/accounts/{employee.id}/deactivate",
                 f"/accounts/{employee.id}/role-request"):
        assert client.post(path, data={"confirm": "y", "reason": "سبب"}).status_code == 400
    assert post(client, f"/accounts/{employee.id}/deactivate", {"confirm": ""}).status_code == 422
    assert employee.status == "active" and not system.commits


def test_actor_privileges_and_version_are_rechecked_under_lock(system):
    leader, _, employee = system.users
    with pytest.raises(services.AccountError) as caught:
        services.set_status(leader.id, 999, employee.id, False, "سبب")
    assert caught.value.status == 403 and employee.status == "active"


def test_rejecting_stale_disabled_employee_request_is_possible(system):
    leader, director, employee = system.users
    services.request_role(leader.id, 1, employee.id, "director", "سبب")
    employee.status = "disabled"
    with pytest.raises(services.AccountError):
        services.decide_role(director.id, 1, system.changes[0].id, True, "سبب")
    services.decide_role(director.id, 1, system.changes[0].id, False, "سبب")
    assert system.changes[0].status == "rejected"


def test_real_search_builder_escapes_wildcards_and_limits_to_twenty(monkeypatch):
    statements = []

    def scalar(statement):
        statements.append(statement)
        return 41

    def scalars(statement):
        statements.append(statement)
        return SimpleNamespace(all=lambda: [])

    monkeypatch.setattr(store.db.session, "scalar", scalar)
    monkeypatch.setattr(store.db.session, "scalars", scalars)
    assert REAL_LIST_EMPLOYEES(2, "A%_B") == ([], 41)
    select_page = statements[1]
    assert select_page._limit_clause.value == 20
    assert select_page._offset_clause.value == 20
    assert "a/%/_b" in select_page.compile().params.values()
    assert "team_attendance.users" in str(select_page)
    assert "employee" in select_page.compile().params.values()


def test_real_lock_builders_request_row_locks_and_refresh_cached_state(monkeypatch):
    statements = []

    def execute(statement):
        statements.append(statement)
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    monkeypatch.setattr(store.db.session, "execute", execute)
    REAL_LOCK_LEADER()
    REAL_LOCK_REQUEST(uuid.uuid4())
    for statement in statements:
        assert statement._for_update_arg is not None
        assert statement.get_execution_options()["populate_existing"] is True


def test_replacement_integrity_failure_rolls_back_without_exposing_details(system, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    leader, director, employee = system.users
    old_versions = leader.session_version, employee.session_version

    def fail_flush():
        raise IntegrityError("private-statement-sentinel", {}, Exception("private-database-sentinel"))

    def rollback():
        system.rollbacks.append(True)
        leader.role, employee.role = "team_leader", "employee"
        leader.session_version, employee.session_version = old_versions

    monkeypatch.setattr(store, "flush", fail_flush)
    monkeypatch.setattr(store, "rollback", rollback)
    response = post(client_for(system, director), "/accounts/replace-leader", {"candidate_id": str(employee.id)})
    assert response.status_code == 409
    assert "private-" not in response.get_data(as_text=True)
    assert system.rollbacks and not system.commits
    assert leader.role == "team_leader" and employee.role == "employee"


def test_pending_role_changes_block_leader_replacement(system):
    leader, director, employee = system.users
    services.request_role(leader.id, 1, employee.id, "director", "سبب")
    with pytest.raises(services.AccountError) as caught:
        services.replace_leader(director.id, 1, employee.id, "سبب", leader.id)
    assert caught.value.status == 409 and not system.flushes


def test_director_sensitive_actions_require_csrf_and_confirmation(system):
    leader, director, employee = system.users
    services.request_role(leader.id, 1, employee.id, "director", "سبب")
    client = client_for(system, director)
    path = f"/accounts/role-requests/{system.changes[0].id}"
    assert client.post(path, data={"decision": "approved", "confirm": "y"}).status_code == 400
    assert client.post("/accounts/replace-leader", data={"candidate_id": str(employee.id), "confirm": "y"}).status_code == 400
    assert post(client, path, {"decision": "approved", "confirm": ""}).status_code == 422
    assert system.changes[0].status == "pending"


def test_no_second_decision_or_session_version_increment(system):
    leader, director, employee = system.users
    services.request_role(leader.id, 1, employee.id, "director", "سبب")
    change = system.changes[0]
    services.decide_role(director.id, 1, change.id, True, "سبب")
    with pytest.raises(services.AccountError) as caught:
        services.decide_role(director.id, 1, change.id, True, "سبب")
    assert caught.value.status == 409 and employee.session_version == 2


def test_status_transitions_and_deleted_records_cannot_be_reactivated(system):
    leader, _, employee = system.users
    employee.status = "deleted"
    with pytest.raises(services.AccountError) as caught:
        services.set_status(leader.id, 1, employee.id, True, "سبب")
    assert caught.value.status == 403
    employee.status = "disabled"
    employee.password_hash = None
    with pytest.raises(services.AccountError) as caught:
        services.set_status(leader.id, 1, employee.id, True, "سبب")
    assert caught.value.status == 409


def test_new_account_cannot_login_until_activation_then_requires_password_change(system, monkeypatch):
    leader_client = client_for(system, system.users[0])
    assert post(leader_client, "/accounts/create", profile_data()).status_code == 302
    new_user = system.users[-1]
    monkeypatch.setattr(auth_store, "find_user", lambda email: new_user if email == new_user.email_normalized else None)
    attempts = []
    monkeypatch.setattr(auth_store, "record_login", lambda user, success, **kwargs: attempts.append(success))
    monkeypatch.setattr(auth_store, "commit", lambda: None)
    client = system.app.test_client()

    def login_new():
        page = client.get("/auth/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)
        return client.post("/auth/login", data={"csrf_token": token,
            "email": new_user.email_normalized, "password": PASSWORD})

    assert login_new().status_code == 200
    assert attempts == [False]
    assert post(leader_client, f"/accounts/{new_user.id}/activate").status_code == 302
    assert login_new().location == "/auth/change-password"
    assert attempts == [False, True]
