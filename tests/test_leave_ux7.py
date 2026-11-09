"""Cancellation presentation tests using connection-forbidden mock repositories."""
from datetime import timedelta
from decimal import Decimal
import pytest
from test_leave import system as phase_a_system, client, hidden
from test_leave_decisions import system as phase_b_system
from test_leave_cancellations import system as base_cancel_system, approved, request_cancel, review
from app.leave import cancellation_routes, cancellation_store


@pytest.fixture
def system(base_cancel_system,monkeypatch):
    monkeypatch.setattr(cancellation_routes,"now_utc",lambda:base_cancel_system.now)
    monkeypatch.setattr(cancellation_store,"restoration_totals",lambda items: {c.id:{"requested":sum(r.requested_restore_days for r in base_cancel_system.cancel_segments if r.cancellation_id==c.id),"approved":None} for c in items})
    return base_cancel_system


@pytest.mark.parametrize("mode",["whole","advanced"])
def test_future_mode_keeps_original_restoration_result(system,mode):
    item,account=approved(system)
    browser=client(system)
    url=f"/leave/{item.id}/cancel"
    tokens=hidden(browser,url)
    response=browser.post(url,data={**tokens,"mode":mode,"selection":"all","reason":"cancel synthetic leave","confirm":"y"})
    assert response.status_code==302
    cancel=system.cancellations[-1]
    row=system.cancel_segments[-1]
    assert row.starts_at==item.segments[0].starts_at and row.ends_at==item.segments[0].ends_at
    assert row.requested_restore_days==Decimal(1) and not row.evidence_notes
    review(system,item,cancel)
    entries=[e for e in system.ledger if e.entry_type=="restoration"]
    assert len(entries)==1 and entries[0].days_delta==Decimal(1)
    assert system.balance(account)==10


@pytest.mark.parametrize("changes,status",[
 ({"mode":"whole","reason":""},422),
 ({"mode":"whole","confirm":""},422),
 ({"mode":"advanced","selection":"all","starts_at":"2026-11-02T11:00"},422),
 ({"mode":"advanced","selection":"all","starts_at":"2026-11-02T11:00","ends_at":"2026-11-02T12:00"},422),
 ({"mode":"advanced","requested_days":"2"},422),
])
def test_employee_inline_errors_preserve_mode_and_values(system,changes,status):
    item,_=approved(system)
    browser=client(system)
    url=f"/leave/{item.id}/cancel"
    data={**hidden(browser,url),"mode":"advanced","selection":"all","reason":"keep this reason","confirm":"y",**changes}
    response=browser.post(url,data=data)
    assert response.status_code==status and 'role="alert"' in response.text and '<form method="post">' in response.text
    if data['reason']:assert data['reason'] in response.text
    if data.get('starts_at'):assert data['starts_at'] in response.text
    if data['mode']=='advanced':assert '<details class="mt-3" open>' in response.text
    assert not system.cancellations


@pytest.mark.parametrize("owner,reviewer",[(0,1),(1,2)])
@pytest.mark.parametrize("started",[False,True])
def test_proof_visibility_and_reviewer_scope(system,monkeypatch,owner,reviewer,started):
    item,_=approved(system,actor=system.users[owner])
    now=system.now+timedelta(days=3) if started else system.now
    monkeypatch.setattr(cancellation_routes,"now_utc",lambda:now)
    cancel=request_cancel(system,item,now=now,evidence="synthetic work reference" if started else "")
    page=client(system,system.users[reviewer]).get(f"/leave/cancellations/{cancel.id}/decision")
    assert page.status_code==200
    assert ('name="proof_confirmed"' in page.text)==started
    assert ('name="proof_'+system.cancel_segments[-1].id.hex+'"' in page.text)==started
    assert '<details open>' in page.text if started else '<details><summary>' in page.text
    assert 'name="confirm"' in page.text and 'value="approved"' in page.text and 'value="rejected"' in page.text
    own=client(system,system.users[owner])
    assert own.get(f"/leave/cancellations/{cancel.id}/decision").status_code==403
    assert 'name="decision"' not in own.get(f"/leave/cancellations/{cancel.id}").text
    detail=client(system,system.users[reviewer]).get(f"/leave/{item.id}")
    assert f'/leave/cancellations/{cancel.id}/decision' in detail.text


@pytest.mark.parametrize("changes,status",[({"reason":""},422),({"confirm":""},422),({"restore":"2"},422)])
def test_reviewer_inline_errors_preserve_values(system,changes,status):
    item,_=approved(system)
    cancel=request_cancel(system,item)
    row=system.cancel_segments[-1]
    browser=client(system,system.users[1]);url=f"/leave/cancellations/{cancel.id}/decision"
    data={**hidden(browser,url),"decision":"approved","reason":"keep reviewer reason","confirm":"y","restore_"+row.id.hex:changes.get('restore','1')}
    data.update({k:v for k,v in changes.items() if k!='restore'})
    response=browser.post(url,data=data)
    assert response.status_code==status and 'role="alert"' in response.text
    assert 'value="approved" checked' in response.text
    assert 'name="decision"' in response.text and 'name="confirm"' in response.text
    if data['reason']:assert data['reason'] in response.text
    assert cancel.status=='pending' and not any(e.entry_type=='restoration' for e in system.ledger)


def test_bad_partial_datetime_keeps_detailed_form(system):
    item,_=approved(system)
    browser=client(system);url=f"/leave/{item.id}/cancel"
    response=browser.post(url,data={**hidden(browser,url),"mode":"advanced","selection":str(item.segments[0].id),"starts_at":"not-date","ends_at":"also-bad","reason":"keep datetime reason","confirm":"y"})
    assert response.status_code==400 and 'role="alert"' in response.text
    assert 'not-date' in response.text and 'keep datetime reason' in response.text
    assert not system.cancellations


def test_started_period_missing_proof_stays_inline(system,monkeypatch):
    item,_=approved(system)
    later=system.now+timedelta(days=3)
    monkeypatch.setattr(cancellation_routes,"now_utc",lambda:later)
    browser=client(system);url=f"/leave/{item.id}/cancel"
    response=browser.post(url,data={**hidden(browser,url),"mode":"advanced","selection":"all","reason":"retain this past reason","confirm":"y"})
    assert response.status_code==422 and 'role="alert"' in response.text
    assert 'name="evidence"' in response.text and 'retain this past reason' in response.text
    assert not system.cancellations


def test_reviewer_missing_work_confirmation_stays_inline(system,monkeypatch):
    item,_=approved(system)
    later=system.now+timedelta(days=3)
    monkeypatch.setattr(cancellation_routes,"now_utc",lambda:later)
    cancel=request_cancel(system,item,now=later,evidence="synthetic reference")
    row=system.cancel_segments[-1];browser=client(system,system.users[1])
    url=f"/leave/cancellations/{cancel.id}/decision"
    response=browser.post(url,data={**hidden(browser,url),"decision":"approved","reason":"keep proof reason","confirm":"y","restore_"+row.id.hex:"1","proof_"+row.id.hex:"checked reference"})
    assert response.status_code==422 and 'role="alert"' in response.text
    assert 'checked reference' in response.text and 'keep proof reason' in response.text
    assert 'name="proof_confirmed"' in response.text and cancel.status=='pending'


def test_history_totals_use_one_unlocked_aggregate(monkeypatch):
    from app.leave.cancellation_store import restoration_totals
    from types import SimpleNamespace
    from sqlalchemy.dialects import postgresql
    import uuid
    keys=[uuid.uuid4(),uuid.uuid4()];queries=[]
    session=SimpleNamespace(execute=lambda q:(queries.append(q) or SimpleNamespace(all=lambda:[(keys[0],Decimal('1.2500'),Decimal('1.0000'))])))
    monkeypatch.setattr(cancellation_store,'db',SimpleNamespace(session=session))
    assert restoration_totals([])=={}
    assert restoration_totals([SimpleNamespace(id=key) for key in keys])[keys[0]]['requested']==Decimal('1.25')
    assert len(queries)==1
    sql=str(queries[0].compile(dialect=postgresql.dialect()))
    assert 'sum(' in sql and 'GROUP BY' in sql and 'FOR UPDATE' not in sql
