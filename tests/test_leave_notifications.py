"""Persisted inbox and WebSocket protocol tests, without a DB or listening server."""
from datetime import timedelta
import json
import time
from types import SimpleNamespace
import uuid

import pytest
from flask import session
from flask_wtf.csrf import generate_csrf
from sqlalchemy.dialects import postgresql

from test_leave import system as phase_a_system, submit, client, hidden
from test_leave_decisions import system as phase_b_system, decide, grant
from app.notifications import store, services, socket_session_valid, socket_stream
from app.models import Notification
from app.leave.services import LeaveError


@pytest.fixture
def system(phase_b_system,monkeypatch):
    system = phase_b_system
    def allowed(user,now):
        rows = []
        for item in system.notifications:
            request = next((r for r in system.requests if r.id == item.entity_id),None)
            if item.recipient_id == user.id and item.expires_at > now and request and (user.role != "employee" or request.requester_id == user.id): rows.append(item)
        return sorted(rows,key=lambda item: (item.created_at,str(item.id)),reverse=True)
    monkeypatch.setattr(store,"inbox",lambda user,now,page: allowed(user,now)[(page-1)*20:page*20])
    monkeypatch.setattr(store,"unread",lambda user,now: sum(n.read_at is None for n in allowed(user,now)))
    monkeypatch.setattr(store,"get",lambda user,key,now: next((n for n in allowed(user,now) if n.id == key),None))
    monkeypatch.setattr(store,"commit",lambda: system.commits.append(True))
    monkeypatch.setattr("app.notifications.now_utc",lambda: system.now)
    return system


def test_new_employee_request_notifies_only_team_leader_and_survives_offline(system):
    item = submit(system)
    assert len(system.notifications) == 1
    notification = system.notifications[0]
    assert notification.recipient_id == system.users[1].id and notification.entity_id == item.id
    assert notification.expires_at == system.now+timedelta(days=30) and notification.read_at is None
    page = client(system,system.users[1]).get("/notifications/")
    assert page.status_code == 200 and "طلب إجازة جديد" in page.text and 'dir="rtl"' in page.text
    assert 'data-mark-notification-read' in page.text and 'border-primary bg-primary-subtle' in page.text
    assert 'data-unread aria-live="polite" hidden></span>' in page.text
    assert notification.read_at is None  # GET renders; the page's CSRF POST performs the write.
    assert client(system).get("/notifications/count").json == {"unread":0}
    assert client(system,system.users[1]).get("/notifications/count").json == {"unread":1}
    assert notification.safe_payload == {"status":"pending"}


@pytest.mark.parametrize("decision",["approved","rejected"])
def test_decision_notification_and_no_duplicate_on_repeated_decision(system,decision):
    item = submit(system)
    grant(system,item)
    decide(system,item,decision=decision,reason="قرار")
    notifications = [n for n in system.notifications if n.recipient_id == item.requester_id]
    assert len(notifications) == 1 and notifications[0].notification_type == "leave_"+decision
    with pytest.raises(LeaveError): decide(system,item,decision=decision,reason="قرار")
    assert len(system.notifications) == 2
    assert client(system).get("/notifications/count").json == {"unread":1}


def test_read_csrf_owner_only_post_idempotence_and_history_retained(system):
    item = submit(system)
    notice = system.notifications[0]
    url = f"/notifications/{notice.id}/read"
    leader = client(system,system.users[1])
    page = leader.get("/notifications/")
    import re
    csrf = re.search(r'name="csrf_token" value="([^"]+)"',page.text).group(1)
    assert leader.get(url).status_code == 405
    assert leader.post(url).status_code == 400
    other = client(system)
    with other.session_transaction() as current: token_value = current.get("csrf_token")
    # Obtain an independent valid CSRF token from the authenticated page.
    fields = hidden(other,"/leave/new")
    assert other.post(url,data={"csrf_token":fields["csrf_token"]}).status_code == 404
    assert leader.post(url,data={"csrf_token":csrf}).status_code == 302
    first_read = notice.read_at
    assert leader.post(url,data={"csrf_token":csrf}).status_code == 302 and notice.read_at == first_read
    assert leader.get("/notifications/count").json == {"unread":0}
    assert notice in system.notifications and "مقروء" in leader.get("/notifications/").text
    assert 'data-mark-notification-read' not in leader.get("/notifications/").text


def test_expired_inbox_items_hidden_and_read_rejected(system):
    submit(system)
    notification = system.notifications[0]
    notification.expires_at = system.now
    leader = client(system,system.users[1])
    assert leader.get("/notifications/count").json == {"unread":0}
    with pytest.raises(LeaveError): services.mark_read(system.users[1].id,1,notification.id,system.now)


def test_query_has_recipient_expiry_and_employee_resource_scope(system):
    from sqlalchemy import select
    employee = store.query(system.users[0],system.now)
    text = str(employee.compile(dialect=postgresql.dialect()))
    assert "notifications.recipient_id =" in text and "notifications.expires_at >" in text
    assert "leave_requests.requester_id =" in text
    leader = str(store.query(system.users[1],system.now).compile(dialect=postgresql.dialect()))
    assert "leave_requests.requester_id =" not in leader


@pytest.mark.parametrize("change",["version","disabled","password_change","expired"])
def test_websocket_session_checks_security_without_passive_idle_refresh(system,change):
    user = system.users[0]
    version,deadline = 1,time.time()+100
    if change == "version": version = 2
    elif change == "disabled": user.status = "disabled"
    elif change == "password_change": user.must_change_password = True
    else: deadline = time.time()-1
    assert not socket_session_valid(user,version,deadline)


def test_websocket_wrong_origin_and_bad_csrf_rejected(system,monkeypatch):
    from flask_login import login_user
    for origin,first in [("https://evil.invalid",json.dumps({"csrf_token":"x"})),("http://localhost",json.dumps({"csrf_token":"bad"}))]:
        socket = SimpleNamespace(close=lambda: calls.append("close"),receive=lambda **kwargs:first,send=lambda x:pytest.fail("must not send"))
        calls = []
        with system.app.test_request_context("/notifications/socket",headers={"Origin":origin}):
            login_user(system.users[0]); session["session_version"] = 1; session["last_activity"] = time.time()
            socket_stream(socket)
        assert calls == ["close"]


def test_websocket_authenticates_and_delivers_persisted_unread_count(system,monkeypatch):
    from flask_login import login_user
    from app import notifications
    submit(system)
    sent,closed,received = [],[],[]
    fake_session = SimpleNamespace(remove=lambda:None,rollback=lambda:None)
    monkeypatch.setattr(notifications,"db",SimpleNamespace(session=fake_session))
    with system.app.test_request_context("/notifications/socket",headers={"Origin":"http://localhost"}):
        login_user(system.users[1]); session["session_version"] = 1; session["last_activity"] = time.time()
        token = generate_csrf()
        def receive(**kwargs):
            received.append(kwargs)
            return json.dumps({"csrf_token":token}) if len(received)==1 else "close"
        socket = SimpleNamespace(receive=receive,send=lambda data:sent.append(json.loads(data)),close=lambda:closed.append(True))
        socket_stream(socket)
    assert sent == [{"unread":1}] and closed == [True]


def test_retention_guard_fails_before_any_file_or_database_write(system,monkeypatch):
    from app import retention
    from app.local_maintenance import LocalMaintenanceError
    def reject(): raise LocalMaintenanceError("sanitized")
    monkeypatch.setattr(retention,"verify_local_target",reject)
    monkeypatch.setattr(retention.documents,"expire",lambda now:pytest.fail("unsafe file cleanup"))
    monkeypatch.setattr(retention.notifications,"purge",lambda now:pytest.fail("unsafe database cleanup"))
    with pytest.raises(LocalMaintenanceError): retention.run_retention()


def test_retention_dispatch_audits_notifications_without_touching_audit_history(system,monkeypatch):
    from app import retention
    calls = []
    monkeypatch.setattr(retention,"verify_local_target",lambda:calls.append("verified"))
    monkeypatch.setattr(retention.documents,"expire",lambda now:{"documents_deleted":0,"document_delete_failures":0})
    monkeypatch.setattr(retention.notifications,"purge",lambda now:(calls.append("expired-only"),2)[1])
    monkeypatch.setattr(retention,"db",SimpleNamespace(session=SimpleNamespace(commit=lambda:calls.append("committed"))))
    result = retention.run_retention()
    assert calls == ["verified","expired-only","committed"] and result["notifications_deleted"] == 2
    assert system.audits[-1].action == "notifications_retention_deleted"


def test_notification_purge_only_deletes_expired_notification_rows(system,monkeypatch):
    statements = []
    monkeypatch.setattr(store,"db",SimpleNamespace(session=SimpleNamespace(execute=lambda sql:(statements.append(sql),SimpleNamespace(rowcount=3))[1])))
    assert store.purge(system.now) == 3
    sql = str(statements[0].compile(dialect=postgresql.dialect()))
    assert sql.startswith("DELETE FROM team_attendance.notifications WHERE") and "expires_at <=" in sql
    assert "audit_logs" not in sql and "documents" not in sql


def test_socket_token_refresh_preserves_idle_timestamp_and_expired_sessions_fail(system):
    browser = client(system)
    last = time.time()-120
    with browser.session_transaction() as current: current["last_activity"] = last
    response = browser.get("/notifications/socket-token")
    assert response.status_code == 200 and isinstance(response.json["csrf_token"],str)
    with browser.session_transaction() as current: assert current["last_activity"] == last
    with browser.session_transaction() as current: current["last_activity"] = time.time()-8*3600
    assert browser.get("/notifications/socket-token").status_code == 302


@pytest.mark.parametrize("extra_active,primary_active,expected", [(False,True,1),(True,True,2),(True,False,1),(False,False,0)])
def test_leader_submission_notifies_all_active_directors_and_saves_without_one(system,extra_active,primary_active,expected):
    from app.models import User
    system.users[2].status = "active" if primary_active else "disabled"
    if extra_active:
        system.users.append(User(id=uuid.uuid4(),role="director",status="active",session_version=1,
            must_change_password=False,display_name="Second director",email_normalized="second@example.invalid",
            password_hash="offline",created_at=system.now))
    system.users.append(User(id=uuid.uuid4(),role="director",status="disabled",display_name="Inactive director"))
    before=len(system.commits)
    item=submit(system,actor=system.users[1])
    notices=[n for n in system.notifications if n.entity_id==item.id]
    assert item in system.requests and len(system.commits)==before+1
    assert len(notices)==expected
    assert {n.recipient_id for n in notices}=={u.id for u in system.users if u.role=="director" and u.status=="active"}
    assert all(n.notification_type=="leave_submitted" and n.recipient_id!=item.requester_id for n in notices)
    assert len({(n.recipient_id,n.event_key) for n in notices})==expected
    for notice in notices:
        receiver=next(u for u in system.users if u.id==notice.recipient_id)
        browser=client(system,receiver);browser.set_cookie("teamattendance_language","en")
        assert browser.get("/notifications/count").json=={"unread":1}
        page=browser.get("/notifications/")
        assert f'/leave/{item.id}/decision' in page.text
        assert browser.get(f'/leave/{item.id}/decision').status_code==200
    assert client(system,system.users[1]).get("/notifications/count").json=={"unread":0}


def test_decided_submission_notice_falls_back_to_details(system):
    item=submit(system,actor=system.users[1]);grant(system,item)
    decide(system,item,actor=system.users[2])
    page=client(system,system.users[2]).get('/notifications/')
    assert f'href="/leave/{item.id}"' in page.text
    assert f'href="/leave/{item.id}/decision"' not in page.text
    assert client(system,system.users[1]).get('/notifications/count').json=={'unread':1}


def test_notification_recipient_and_action_queries_are_bounded_read_only(monkeypatch):
    from unittest.mock import Mock
    original=store.active_directors
    session=SimpleNamespace(scalars=Mock(return_value=SimpleNamespace(all=lambda:[])))
    monkeypatch.setattr(store,'db',SimpleNamespace(session=session))
    original()
    query=session.scalars.call_args.args[0]
    sql=str(query.compile(dialect=postgresql.dialect()))
    assert 'users.role =' in sql and 'users.status =' in sql and query._for_update_arg is None
    assert set(query.compile().params.values())=={'director','active'}
    session.scalars.reset_mock()
    user=SimpleNamespace(id=uuid.uuid4(),role='director')
    items=[SimpleNamespace(entity_id=uuid.uuid4(),notification_type='leave_submitted') for _ in range(20)]
    store.pending_decision_ids(user,items)
    session.scalars.assert_called_once()
    query=session.scalars.call_args.args[0]
    assert query._for_update_arg is None and 'pending' in query.compile().params.values()
    assert 'team_leader' in query.compile().params.values()
    session.scalars.reset_mock()
    user.role='employee'
    assert store.pending_decision_ids(user,items)==set()
    session.scalars.assert_not_called()
