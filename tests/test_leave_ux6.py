"""Presentation regressions; existing mock unit of work forbids connections."""
import re
from decimal import Decimal
from types import SimpleNamespace
from pathlib import Path
import subprocess
import uuid

import pytest
from flask_babel import force_locale
from sqlalchemy.dialects import postgresql
from test_leave import system as phase_a_system, submit, client, hidden
from test_leave_decisions import system as phase_b_system
from test_leave_cancellations import system, approved, request_cancel
from app.i18n import day_quantity
from app.leave import store, cancellation_store
from app.notifications import store as notices
from app.leave.store import listing as real_listing
from app.leave.cancellation_store import pending_for_requests as real_pending
from app.notifications.store import cancellation_links as real_links


@pytest.mark.parametrize("value, expected", [("21.0000","21"),("1.2500","1.25"),("-1.0000","-1"),("0.0000","0"),("-0.00","0"),("0.0001","0.0001"),("1000","1000")])
def test_day_quantity(value, expected):
    assert day_quantity(Decimal(value)) == expected


@pytest.mark.parametrize("fields, status, field", [
    ({"decision":"approved","reason":"keep this"},409,"allow_negative"),
    ({"decision":"rejected","reason":""},422,"reason"),
    ({"decision":"approved","reason":"keep this","allow_negative":"y","negative_reason":""},422,"negative_reason"),
    ({"decision":"rejected","reason":"keep this","confirm":""},422,"confirm"),
])
@pytest.mark.parametrize("locale", ["ar", "en"])
def test_inline_decision_errors_keep_form_and_values(system, fields, status, field, locale):
    item = submit(system)
    browser = client(system, system.users[1])
    browser.set_cookie("teamattendance_language",locale)
    url = f"/leave/{item.id}/decision"
    tokens = hidden(browser, url)
    response = browser.post(url, data={**tokens,"confirm":"y",**fields})
    assert response.status_code == status
    assert 'data-leave-decision' in response.text and 'role="alert"' in response.text
    assert f'id="{field}"' in response.text
    assert response.text.count('class="text-danger"') >= 1
    assert f'value="{fields["decision"]}" checked' in response.text
    if fields["reason"]:
        assert fields["reason"] in response.text
    if fields.get("allow_negative"):
        assert "checked" in re.search(r'<input[^>]*id="allow_negative"[^>]*>',response.text)[0]
    assert response.text.count('data-balance-box') == 1
    assert item.status == "pending" and not any(e.entry_type == "deduction" for e in system.ledger)


@pytest.mark.parametrize("requester_index,reviewer_index", [(0,1),(1,2)])
def test_cancellation_form_only_for_reviewer_and_detail_link(system, requester_index, reviewer_index, monkeypatch):
    from app.leave import cancellation_routes
    monkeypatch.setattr(cancellation_routes,"now_utc",lambda:system.now)
    item, _ = approved(system, actor=system.users[requester_index])
    cancel = request_cancel(system, item)
    reviewer = client(system,system.users[reviewer_index])
    detail = reviewer.get(f"/leave/{item.id}")
    assert detail.status_code == 200
    assert detail.text.count(f'href="/leave/cancellations/{cancel.id}/decision"') == 1
    page = reviewer.get(f"/leave/cancellations/{cancel.id}")
    assert page.status_code == 200 and 'name="decision"' in page.text and 'name="confirm"' in page.text
    assert "reason" in page.text
    owner = client(system,system.users[requester_index])
    assert 'name="decision"' not in owner.get(f"/leave/cancellations/{cancel.id}").text
    assert owner.get(f"/leave/cancellations/{cancel.id}/decision").status_code == 403
    monkeypatch.setattr(cancellation_store,"pending_for_requests",lambda items,user:{item.id:cancel.id})
    listing = reviewer.get("/leave/")
    assert f'/leave/cancellations/{cancel.id}' in listing.text and 'badge text-bg-warning' in listing.text


def test_bounded_cancellation_queries_and_notification_target(system, monkeypatch):
    item, _ = approved(system)
    cancel = request_cancel(system,item)
    class Result:
        def all(self): return [cancel]
    statements=[]
    session=SimpleNamespace(scalars=lambda query:(statements.append(query) or Result()))
    monkeypatch.setattr(cancellation_store,"db",SimpleNamespace(session=session))
    assert real_pending([item],system.users[1]) == {item.id:cancel.id}
    assert real_pending([item],system.users[0]) == {}
    assert len(statements)==1
    notice=next(n for n in system.notifications if n.notification_type=="leave_cancellation_requested")
    monkeypatch.setattr(notices,"db",SimpleNamespace(session=session))
    assert real_links([notice]) == {notice.id:cancel.id}
    assert len(statements)==2
    assert "FOR UPDATE" not in str(statements[-1].compile(dialect=postgresql.dialect()))


def test_negative_reason_visibility_js():
    source=Path("app/static/js/leave-decision.js").read_text()
    program="""
const assert=require('node:assert/strict');
let callback;const checkbox={checked:false,addEventListener:(event,fn)=>{callback=fn;}};
const reason={hidden:false,querySelector:()=>null};
global.document={querySelector:()=>({querySelector:(selector)=>selector==='[name=allow_negative]'?checkbox:reason})};
"""+source+"""
assert.equal(reason.hidden,true);checkbox.checked=true;callback();assert.equal(reason.hidden,false);
checkbox.checked=false;callback();assert.equal(reason.hidden,true);
"""
    subprocess.run(["node","-e",program],check=True,capture_output=True)


def test_cancellation_priority_precedes_pagination_and_is_role_scoped(system,monkeypatch):
    statements=[]
    class Result:
        def all(self): return []
    session=SimpleNamespace(scalar=lambda q:0,scalars=lambda q:(statements.append(q) or Result()))
    monkeypatch.setattr(store,"db",SimpleNamespace(session=session))
    real_listing(None,2,reviewer=system.users[1])
    sql=str(statements[-1].compile(dialect=postgresql.dialect()))
    assert "ORDER BY (EXISTS" in sql and "leave_cancellation_requests.status" in sql
    assert "LIMIT" in sql and "OFFSET" in sql and "FOR UPDATE" not in sql
    assert "employee" in statements[-1].compile().params.values()
    real_listing(None,1,reviewer=system.users[2])
    assert "team_leader" in statements[-1].compile().params.values()
    real_listing(system.users[0].id,1,reviewer=system.users[0])
    assert "ORDER BY (EXISTS" not in str(statements[-1].compile())


def test_cancellation_notification_opens_its_own_request(system,monkeypatch):
    item,_=approved(system)
    cancel=request_cancel(system,item)
    notice=next(n for n in system.notifications if n.notification_type=="leave_cancellation_requested")
    monkeypatch.setattr(notices,"inbox",lambda *args:[notice])
    monkeypatch.setattr(notices,"cancellation_links",lambda items:{notice.id:cancel.id})
    page=client(system,system.users[1]).get("/notifications/")
    assert page.status_code==200
    assert f'href="/leave/cancellations/{cancel.id}"' in page.text
    assert f'href="/leave/{item.id}/decision"' not in page.text


def test_decided_cancellation_has_no_decision_form(system,monkeypatch):
    from app.leave import cancellation_routes
    monkeypatch.setattr(cancellation_routes,"now_utc",lambda:system.now)
    item,_=approved(system)
    cancel=request_cancel(system,item)
    cancel.status="rejected"
    page=client(system,system.users[1]).get(f"/leave/cancellations/{cancel.id}")
    assert page.status_code==200 and 'name="decision"' not in page.text


@pytest.mark.parametrize("locale",["ar","en"])
@pytest.mark.parametrize("value",[1,2,3,10,11,21,-1,-2,Decimal("1.25")])
def test_day_label_grammar_and_sign(system,locale,value):
    from app.i18n import day_label,plural_count
    with system.app.test_request_context(), force_locale(locale):
        text=day_label(value)
        assert day_quantity(value) in text
        assert plural_count(value)==plural_count(abs(value))
        if locale=="en":
            assert text == day_quantity(value)+(" day" if abs(value)==1 else " days")
        else:
            units={1:"\u064a\u0648\u0645",2:"\u064a\u0648\u0645\u0627\u0646",3:"\u0623\u064a\u0627\u0645",10:"\u0623\u064a\u0627\u0645",11:"\u064a\u0648\u0645\u064b\u0627",21:"\u064a\u0648\u0645\u064b\u0627"}
            assert text==day_quantity(value)+" "+units.get(abs(value),"\u064a\u0648\u0645")
