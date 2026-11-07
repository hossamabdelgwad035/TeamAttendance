"""Phase E unit-of-work and HTTP tests; inherited engine guard forbids connections."""
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from copy import deepcopy
import uuid

import pytest
from test_leave import system as phase_a_system, submit, client, hidden
from test_leave_decisions import system as phase_b_system, grant, decide
from app.leave import finance as service, finance_store as repo, store, services
from app.models import LeaveYear, LeaveAccount, LeaveBalanceAdjustment, LeaveLedgerEntry, LeaveImpactReview


@pytest.fixture
def system(phase_b_system,monkeypatch):
    s = phase_b_system
    s.years,s.adjustments,s.reviews = [s.year],[],[]
    s.year.reason = "السنة الأصلية"
    s.blocked = False
    monkeypatch.setattr("app.leave.finance_routes.now_utc",lambda: s.now)
    def persist(row):
        if isinstance(row,LeaveYear): s.years.append(row)
        elif isinstance(row,LeaveAccount):
            row.user = next(u for u in s.users if u.id == row.user_id)
            row.leave_type = s.types[0]
            s.accounts.append(row)
        elif isinstance(row,LeaveBalanceAdjustment): s.adjustments.append(row)
        elif isinstance(row,LeaveLedgerEntry):
            assert row.entry_type == "adjustment"
            source = next(a for a in s.adjustments if a.id == row.adjustment_id)
            assert source.status == "approved" and source.days_delta == row.days_delta
            assert source.account_id == row.account_id and source.reviewed_by_id == row.actor_id
            assert all(e.operation_id != row.operation_id and e.adjustment_id != row.adjustment_id for e in s.ledger)
            s.ledger.append(row)
        elif isinstance(row,LeaveImpactReview): s.reviews.append(row)
        else: pytest.fail("Unexpected Phase E write")
    def accounts(owner=None,year_id=None,lock=False):
        return sorted([a for a in s.accounts if (owner is None or a.user_id == owner) and
            (year_id is None or a.leave_year_id == year_id)],key=lambda a:str(a.id))
    def balance(a):
        if a is None: return Decimal(0)
        if a.summarized_at:
            return a.final_balance_days+sum((e.days_delta for e in s.ledger if e.account_id == a.id and e.effective_at>a.summarized_at),Decimal(0))
        return sum((e.days_delta for e in s.ledger if e.account_id == a.id),Decimal(0))
    monkeypatch.setattr(repo,"add",persist)
    monkeypatch.setattr(repo,"flush",lambda: s.guards.append("flush"))
    monkeypatch.setattr(repo,"commit",lambda: s.commits.append(True))
    monkeypatch.setattr(repo,"years",lambda: s.years)
    monkeypatch.setattr(repo,"year",lambda key,lock=False: next((y for y in s.years if y.id == key),None))
    monkeypatch.setattr(repo,"year_audits",lambda key: [a.operation_id for a in s.audits if a.entity_type == "leave_years" and a.entity_id == key])
    monkeypatch.setattr(repo,"participants",lambda: s.users)
    monkeypatch.setattr(repo,"accounts",accounts)
    monkeypatch.setattr(repo,"account",lambda key,lock=False: next((a for a in s.accounts if a.id == key),None))
    monkeypatch.setattr(repo,"entries",lambda key: sorted([e for e in s.ledger if e.account_id == key],key=lambda e:str(e.id)))
    monkeypatch.setattr(repo,"leaves_taken",lambda account,page=1: ([],False))
    monkeypatch.setattr(repo,"adjustments",lambda key=None: [a for a in s.adjustments if key is None or a.account_id == key])
    monkeypatch.setattr(repo,"adjustment",lambda key,lock=False: next((a for a in s.adjustments if a.id == key),None))
    monkeypatch.setattr(repo,"operation",lambda key: next((a for a in s.adjustments if a.operation_id == key),None))
    monkeypatch.setattr(repo,"impacts",lambda: s.reviews)
    monkeypatch.setattr(repo,"impact",lambda key,lock=False: next((r for r in s.reviews if r.id == key),None))
    monkeypatch.setattr(repo,"affected_requests",lambda key: [r for r in s.requests if r.status in ("approved","partially_cancelled","cancelled") and any(seg.leave_year_id == key for seg in r.segments)])
    monkeypatch.setattr(repo,"blockers",lambda key: s.blocked or any(r.status == "pending" for r in s.reviews) or any(a.status == "pending" for a in s.adjustments))
    monkeypatch.setattr(repo,"retention_deadline",lambda now: now+timedelta(days=184))
    monkeypatch.setattr(store,"balance",balance)
    monkeypatch.setattr(store,"pending_impacts",lambda key: any(r.request_id == key and r.status == "pending" for r in s.reviews))
    monkeypatch.setattr(store,"recent_leaves",lambda owner,today: [])
    s.balance = balance
    return s


def account(s,owner=0,days="5",year=None):
    y = year or s.year
    a = LeaveAccount(id=uuid.uuid4(),user_id=s.users[owner].id,leave_type_id=s.types[0].id,leave_year_id=y.id)
    repo.add(a)
    if Decimal(days):
        s.ledger.append(LeaveLedgerEntry(id=uuid.uuid4(),operation_id=uuid.uuid4(),account_id=a.id,entry_type="grant",
            days_delta=Decimal(days),reason="رصيد اختبار سابق",effective_at=s.now-timedelta(days=1)))
    return a


def adjust(s,a,actor=1,delta="2",**changes):
    data = dict(actor_id=s.users[actor].id,version=1,user_id=a.user_id,type_id=a.leave_type_id,year_id=a.leave_year_id,
        delta=delta,reason="تصحيح موثق",reference="قرار ١",expected=service.account_state(a),operation_id=uuid.uuid4(),
        negative=False,closed=False,now=s.now)
    data.update(changes)
    return service.propose(**data)


def decision(s,row,actor=2,**changes):
    data = dict(actor_id=s.users[actor].id,version=1,key=row.id,expected=service.adjustment_state(row),decision="approved",
        reason="موافقة موثقة",negative=False,closed=False,now=s.now)
    data.update(changes)
    return service.decide_adjustment(**data)


def close(s,**changes):
    s.year.ends_on = date(2026,10,31)
    data = dict(actor_id=s.users[1].id,version=1,key=s.year.id,expected=service.close_state(s.year),reason="إغلاق موثق",now=s.now)
    data.update(changes)
    return service.close_year(**data)


def review(s,r,choice="keep",actor=1,**changes):
    item = next(i for i in s.requests if i.id == r.request_id)
    data = dict(actor_id=s.users[actor].id,version=1,key=r.id,expected=service.impact_state(r,item),choice=choice,
        delta="",reason="مراجعة موثقة",reference="قرار أثر ١",negative=False,closed=False,now=s.now)
    data.update(changes)
    return service.review_impact(**data)


def change_year(s,**changes):
    data = dict(actor_id=s.users[1].id,version=1,key=s.year.id,expected=service.year_state(s.year),code="2026 revised",
        start=s.year.starts_on,end=date(2026,10,31),reason="تعديل حدود السنة",now=s.now)
    data.update(changes)
    return service.configure_year(**data)


def test_employee_adjustment_is_compensating_and_audited(system):
    a = account(system)
    original = system.ledger[0]
    original_values = (original.id,original.days_delta,original.reason)
    row = adjust(system,a,delta="1.2500")
    assert row.status == "approved" and system.balance(a) == Decimal("6.2500")
    assert (original.id,original.days_delta,original.reason) == original_values
    e = system.ledger[-1]
    assert e.adjustment_id == row.id and e.actor_id == system.users[1].id and e.effective_at == system.now
    audit = next(x for x in system.audits if x.action == "leave_balance_adjusted")
    assert audit.old_values["balance_days"] == "5" and audit.new_values["balance_days"] == "6.2500"
    assert "قرار ١" in row.reason and system.guards[:2] == ["leader","actor"]


def test_leader_own_request_requires_director_and_cannot_self_approve(system):
    a = account(system,1)
    row = adjust(system,a)
    assert row.status == "pending" and system.balance(a) == 5
    with pytest.raises(services.LeaveError): decision(system,row,actor=1)
    assert len(system.ledger) == 1
    decision(system,row)
    assert row.reviewed_by_id == system.users[2].id and system.balance(a) == 7
    with pytest.raises(services.LeaveError): decision(system,row)
    assert len(system.ledger) == 2


@pytest.mark.parametrize("actor,owner",[(0,0),(2,0),(1,2),(3,0)])
def test_adjustment_role_matrix_rejects_unauthorized(system,actor,owner):
    a = account(system,owner)
    with pytest.raises(services.LeaveError): adjust(system,a,actor=actor)
    assert len(system.ledger) == 1 and not system.adjustments


def test_director_can_adjust_leader_not_employees(system):
    a = account(system,1)
    row = adjust(system,a,actor=2)
    assert row.status == "approved" and row.reviewed_by_id == system.users[2].id


@pytest.mark.parametrize("delta",["0","NaN","Infinity","1.00001","100000000","1e999999999","-1e999999999",True,1.5,None])
def test_invalid_adjustment_amounts(system,delta):
    a = account(system)
    with pytest.raises(services.LeaveError): adjust(system,a,delta=delta)
    assert len(system.ledger) == 1


def test_negative_balance_needs_explicit_authorization(system):
    a = account(system)
    with pytest.raises(services.LeaveError): adjust(system,a,delta="-6")
    assert len(system.ledger) == 1
    adjust(system,a,delta="-6",negative=True)
    assert system.balance(a) == -1


@pytest.mark.parametrize("changes",[{"reason":""},{"reference":""},{"version":2}])
def test_reason_reference_and_current_session_required(system,changes):
    a = account(system)
    with pytest.raises(services.LeaveError): adjust(system,a,**changes)
    assert len(system.ledger) == 1


def test_duplicate_operation_and_stale_state_rejected(system):
    a = account(system)
    expected,operation = service.account_state(a),uuid.uuid4()
    adjust(system,a,operation_id=operation)
    with pytest.raises(services.LeaveError): adjust(system,a,operation_id=operation)
    with pytest.raises(services.LeaveError): adjust(system,a,expected=expected)
    assert len(system.ledger) == 2


def test_leader_pending_rejection_never_changes_ledger(system):
    a = account(system,1)
    row = adjust(system,a)
    decision(system,row,decision="rejected")
    assert row.status == "rejected" and system.balance(a) == 5 and len(system.ledger) == 1


def test_new_year_zero_grants_no_carryover_and_separate_accounts(system):
    old = account(system)
    key = uuid.uuid4()
    y = service.configure_year(system.users[1].id,1,key,service.digest([service.year_basis(system.year)]),
        "2027",date(2027,1,1),date(2027,12,31),"السنة الجديدة",system.now)
    assert y.status == "planned"
    service.open_year(system.users[1].id,1,key,service.year_state(y),"فتح موثق",system.now)
    assert y.status == "open" and len(system.ledger) == 1 and len(system.accounts) == 1
    expected = service.digest({"year":service.year_basis(y),"user":str(old.user_id),"type":str(old.leave_type_id)})
    service.propose(system.users[1].id,1,old.user_id,old.leave_type_id,key,"3","تخصيص صريح","قرار مصدر",
        expected,uuid.uuid4(),False,False,system.now)
    new = next(a for a in system.accounts if a.leave_year_id == key)
    assert system.balance(new) == 3 and system.balance(old) == 5
    assert system.ledger[-1].entry_type == "adjustment"


def test_overlap_year_and_director_year_management_rejected(system):
    with pytest.raises(services.LeaveError): change_year(system,actor_id=system.users[2].id)
    with pytest.raises(services.LeaveError):
        service.configure_year(system.users[1].id,1,uuid.uuid4(),service.digest([service.year_basis(system.year)]),
            "overlap",date(2026,6,1),date(2027,1,1),"سبب",system.now)


def approved(s,owner=0):
    item = submit(s,actor=s.users[owner])
    a = grant(s,item)
    a.user,a.leave_type = s.users[owner],s.types[0]
    for e in s.ledger:
        e.effective_at = s.now-timedelta(days=1)
    decide(s,item,actor=s.users[2] if owner == 1 else s.users[1])
    return item,a


def test_year_change_flags_approved_preserves_calculation_and_keep_history(system):
    item,a = approved(system)
    original = [(s.id,s.leave_year_id,s.day_quantity,s.starts_at,s.ends_at) for s in item.segments]
    ledger = [(e.id,e.days_delta) for e in system.ledger]
    change_year(system)
    r = system.reviews[0]
    assert r.status == "pending" and r.old_days == 1 and r.proposed_days == 0
    assert item.attendance_review_required and item.policy_snapshot["year_config_history"]
    assert not service.historical_year_allowed(item,item.segments[0],system.year)
    review(system,r)
    assert r.status == "rejected" and service.historical_year_allowed(item,item.segments[0],system.year)
    assert [(s.id,s.leave_year_id,s.day_quantity,s.starts_at,s.ends_at) for s in item.segments] == original
    assert [(e.id,e.days_delta) for e in system.ledger] == ledger
    assert item.policy_snapshot["year_basis_decisions"][0]["choice"] == "keep"
    assert item.attendance_review_required
    with pytest.raises(services.LeaveError): review(system,r)


def test_year_impact_explicit_adjustment_and_no_duplicates(system):
    item,a = approved(system)
    change_year(system)
    r = system.reviews[0]
    review(system,r,choice="adjust",delta="0.5000")
    assert r.status == "accepted" and system.balance(a) == Decimal("9.5000")
    assert system.ledger[-1].impact_review_id == r.id
    assert system.ledger[-1].entry_type == "adjustment"
    with pytest.raises(services.LeaveError): review(system,r,choice="adjust",delta="0.5")
    assert len(system.ledger) == 3


def test_leader_impact_only_director_may_review(system):
    item,a = approved(system,1)
    change_year(system)
    r = system.reviews[0]
    with pytest.raises(services.LeaveError): review(system,r)
    review(system,r,actor=2,choice="adjust",delta="1")
    assert system.balance(a) == 10 and r.reviewed_by_id == system.users[2].id


def test_closing_preserves_final_summary_ledger_and_no_carryover(system):
    a = account(system)
    own = account(system,1,days="-2")
    original = [(e.id,e.days_delta) for e in system.ledger]
    close(system)
    assert system.year.status == "closed" and a.final_balance_days == 5 and own.final_balance_days == -2
    assert a.summarized_at == system.now and a.ledger_retain_until > system.now+timedelta(days=180)
    assert original == [(e.id,e.days_delta) for e in system.ledger]
    assert len(system.years) == 1 and len(system.accounts) == 2
    assert system.audits[-1].action == "leave_year_closed" and system.audits[-1].new_values["carryover"] is False
    with pytest.raises(services.LeaveError): close(system)


def test_close_blocked_for_pending_and_future_entries(system):
    a = account(system)
    system.blocked = True
    with pytest.raises(services.LeaveError): close(system)
    system.blocked = False
    system.ledger[0].effective_at = system.now+timedelta(minutes=1)
    with pytest.raises(services.LeaveError): close(system)
    assert system.year.status == "open" and a.summarized_at is None


def test_current_year_and_unauthorized_closing_blocked(system):
    with pytest.raises(services.LeaveError):
        service.close_year(system.users[1].id,1,system.year.id,service.close_state(system.year),"سبب",system.now)
    with pytest.raises(services.LeaveError): close(system,actor_id=system.users[2].id)


def test_closed_year_only_explicit_correction_preserves_original_summary(system):
    a = account(system)
    close(system)
    original_summary = (a.final_balance_days,a.summarized_at)
    with pytest.raises(services.LeaveError): adjust(system,a)
    adjust(system,a,closed=True)
    assert system.balance(a) == 7 and (a.final_balance_days,a.summarized_at) == original_summary
    assert system.ledger[-1].effective_at > a.summarized_at
    assert system.audits[-1].action == "closed_year_balance_corrected"
    with pytest.raises(services.LeaveError): change_year(system)
    item = SimpleNamespace(id=uuid.uuid4(),policy_snapshot={})
    segment = SimpleNamespace(leave_year_id=system.year.id,work_date=date(2026,10,1))
    assert not service.historical_year_allowed(item,segment,system.year)


def test_closed_leader_correction_requires_director_explicit_approval(system):
    a = account(system,1)
    close(system)
    row = adjust(system,a,closed=True)
    with pytest.raises(services.LeaveError): decision(system,row)
    assert len(system.ledger) == 1
    decision(system,row,closed=True)
    assert system.balance(a) == 7 and a.final_balance_days == 5


def test_restoration_retains_ambiguous_calendar_year_guard(system,monkeypatch):
    item = SimpleNamespace(id=uuid.uuid4(),policy_snapshot={})
    segment = SimpleNamespace(leave_year_id=system.year.id,work_date=date(2026,10,1))
    assert service.historical_year_allowed(item,segment,system.year)
    monkeypatch.setattr(store,"years",lambda day: [system.year,system.year])
    assert not service.historical_year_allowed(item,segment,system.year)


def path(s,a):
    return f"/balances/adjust?user_id={a.user_id}&type_id={a.leave_type_id}&year_id={a.leave_year_id}"


def test_http_adjustment_csrf_confirmation_signed_scope_and_rtl(system):
    a = account(system)
    c = client(system,system.users[1])
    url = path(system,a)
    fields = hidden(c,url)
    payload = dict(fields,days="2",reason="سبب موثق",reference="قرار",confirm="y")
    assert c.post(url,data={k:v for k,v in payload.items() if k != "csrf_token"}).status_code == 400
    assert c.post(url,data={**payload,"confirm":""}).status_code == 422
    assert c.post(url,data={**payload,"token":"tampered"}).status_code == 400
    assert c.post(url,data={**payload,"role":"director"}).status_code == 400
    assert not system.adjustments
    assert c.post(url,data=payload).status_code == 302
    response = c.get(f"/balances/accounts/{a.id}")
    body = response.get_data(as_text=True)
    assert response.status_code == 200 and 'lang="ar"' in body and 'dir="rtl"' in body
    assert "7" in body and "قرار" in body and response.headers["Cache-Control"] == "no-store"
    assert c.post(url,data=payload).status_code == 409


def test_http_ownership_director_read_only_and_unknown_ids(system):
    a = account(system)
    outsider = client(system,system.users[3])
    assert outsider.get(f"/balances/accounts/{a.id}").status_code == 403
    assert outsider.get(path(system,a)).status_code == 403
    director = client(system,system.users[2])
    assert director.get(f"/balances/accounts/{a.id}").status_code == 200
    assert director.get(path(system,a)).status_code == 403
    assert director.get("/balances/years/new").status_code == 403
    assert client(system).get(f"/balances/accounts/{uuid.uuid4()}").status_code == 404


def test_http_year_pages_and_pending_director_decision(system):
    a = account(system,1)
    row = adjust(system,a)
    c = client(system,system.users[2])
    url = f"/balances/adjustments/{row.id}/decision"
    fields = hidden(c,url)
    response = c.post(url,data={**fields,"decision":"approved","reason":"قرار المدير","confirm":"y"})
    assert response.status_code == 302 and system.balance(a) == 7
    tl = client(system,system.users[1])
    assert tl.get("/balances/").status_code == 200
    assert tl.get("/balances/adjust").status_code == 200
    assert tl.get("/balances/years/new").status_code == 200
    assert tl.get(f"/balances/years/{system.year.id}/edit").status_code == 200


def test_http_impact_read_and_review_scope(system):
    item,a = approved(system)
    change_year(system)
    r = system.reviews[0]
    url = f"/balances/impacts/{r.id}"
    assert client(system).get(url).status_code == 200
    assert client(system,system.users[3]).get(url).status_code == 403
    c = client(system,system.users[1])
    assert c.get("/balances/impacts").status_code == 200
    fields = hidden(c,url)
    assert c.post(url,data={**fields,"choice":"keep","reason":"احتفاظ بالتاريخ","confirm":"y"}).status_code == 302
    assert r.status == "rejected" and len(system.ledger) == 2


def test_impact_rechecks_request_identity_after_lock(system,monkeypatch):
    item,a = approved(system)
    change_year(system)
    r = system.reviews[0]
    expected = service.impact_state(r,item)
    original_get = store.get_request
    def changed(key,lock=False):
        result = original_get(key,lock)
        if lock:
            return SimpleNamespace(requester_id=system.users[3].id)
        return result
    monkeypatch.setattr(store,"get_request",changed)
    with pytest.raises(services.LeaveError) as error: review(system,r,expected=expected)
    assert error.value.status == 403 and r.status == "pending" and len(system.ledger) == 2


def test_http_year_creation_opening_and_closing(system):
    c = client(system,system.users[1])
    url = "/balances/years/new"
    fields = hidden(c,url)
    response = c.post(url,data={**fields,"code":"2027","starts_on":"2027-01-01","ends_on":"2027-12-31",
        "reason":"إعداد السنة","confirm":"y"})
    assert response.status_code == 302
    y = system.years[-1]
    assert response.location.endswith(f"/balances/years/{y.id}/open")
    url = f"/balances/years/{y.id}/open"
    fields = hidden(c,url)
    assert c.post(url,data={**fields,"reason":"فتح دون منح","confirm":"y"}).status_code == 302
    assert y.status == "open" and not system.ledger
    a = account(system)
    system.year.ends_on = date(2026,10,31)
    url = f"/balances/years/{system.year.id}/close"
    fields = hidden(c,url)
    assert c.post(url,data={**fields,"reason":"إغلاق دون ترحيل","confirm":"y"}).status_code == 302
    assert system.year.status == "closed" and a.final_balance_days == 5
    assert "السنة مغلقة" in c.get(f"/balances/accounts/{a.id}").get_data(as_text=True)


@pytest.mark.parametrize("locale", ["ar", "en"])
def test_balance_year_guidance_and_simple_confirmation(system, locale):
    import re
    from html.parser import HTMLParser
    class Tags(HTMLParser):
        def __init__(self, body):
            super().__init__()
            self.tags = []
            self.feed(body)
        def handle_starttag(self, tag, attrs):
            self.tags.append((tag, dict(attrs)))
        def field(self, name):
            return next(attrs for tag, attrs in self.tags if tag == "input" and attrs.get("name") == name)
    c = client(system, system.users[1])
    c.set_cookie("teamattendance_language", locale)
    def page(url):
        response = c.get(url)
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert f'lang="{locale}"' in body
        assert f'dir="{"rtl" if locale == "ar" else "ltr"}"' in body
        return Tags(body)
    planned = LeaveYear(id=uuid.uuid4(), code="2027", status="planned",
                       starts_on=date(2027, 1, 1), ends_on=date(2027, 12, 31))
    system.years.append(planned)
    soup = page("/balances/adjust")
    body = c.get("/balances/adjust").get_data(as_text=True)
    options = re.search(r'<select name="year_id".*?</select>', body, re.S).group()
    assert re.findall(r'<option value="([^"]+)"', options) == [str(system.year.id)]
    system.year.status = "closed"
    soup = page("/balances/adjust")
    assert not any(tag == "select" for tag, attrs in soup.tags)
    assert any(attrs.get("href") == f"/balances/years/{planned.id}/open" for tag, attrs in soup.tags)
    system.years.clear()
    soup = page("/balances/adjust")
    assert not any(tag == "select" for tag, attrs in soup.tags)
    assert any(attrs.get("href") == "/balances/years/new" for tag, attrs in soup.tags)
    system.years.append(planned)
    for url in ("/balances/years/new", f"/balances/years/{planned.id}/open"):
        soup = page(url)
        expected = ("بداية سنة الإجازات" if locale == "ar" else "Start of leave year") if url.endswith("new") else ("فتح سنة الإجازات" if locale == "ar" else "Opening the leave year")
        assert soup.field("reason")["value"] == expected
        assert soup.field("confirm")["type"] == "hidden"
        if url.endswith("new"):
            assert soup.field("starts_on")["type"] == "date"
            assert soup.field("ends_on")["type"] == "date"
        fields = hidden(c, url)
        response = c.post(url, data={**fields, "reason": "", "confirm": ""})
        assert response.status_code == 422
    for action in ("edit", "close"):
        soup = page(f"/balances/years/{planned.id}/{action}")
        assert soup.field("confirm")["type"] == "checkbox"


def test_planned_year_error_keeps_rule_and_offers_open_link(system):
    c = client(system, system.users[1])
    system.year.status = "planned"
    url = f"/balances/adjust?user_id={system.users[0].id}&type_id={system.types[0].id}&year_id={system.year.id}"
    fields = hidden(c, url)
    response = c.post(url, data={**fields, "days": "21", "reason": "Opening", "reference": "Opening", "confirm": "y"})
    assert response.status_code == 409
    assert f'/balances/years/{system.year.id}/open' in response.get_data(as_text=True)
    assert not system.accounts and not system.adjustments and not system.ledger


@pytest.mark.parametrize("locale", ["ar", "en"])
def test_balance_types_close_guidance_dates_and_leader_checklist(system, locale):
    from app.models import LeaveType
    from flask import template_rendered
    other = LeaveType(id=uuid.uuid4(), code="unpaid", name="Unpaid", is_active=True,
                      deducts_balance=False, requires_medical_document=False, is_sick=False)
    system.types.append(other)
    browser = client(system, system.users[1])
    browser.set_cookie("teamattendance_language", locale)
    response = browser.get("/balances/adjust")
    import re
    select = re.search(r'<select name="type_id".*?</select>', response.text, re.S).group()
    assert f'value="{system.types[0].id}"' in select and str(other.id) not in select
    response = browser.get("/balances/")
    assert response.status_code == 200 and f'/years/{system.year.id}/close' not in response.text
    assert '<bdi dir="ltr">31/12/2026</bdi>' in response.text
    system.year.ends_on = date(2026, 10, 31)
    assert f'/years/{system.year.id}/close' in browser.get("/balances/").text
    system.year.ends_on = date(2026, 12, 31)
    captured = []
    def context(sender, template, context, **extra):
        captured.append(context)
    with template_rendered.connected_to(context, system.app):
        response = browser.get("/auth/")
        assert response.status_code == 200
        assert [step["done"] for step in captured[-1]["setup_steps"]] == [True, True, False, True]
        account(system, owner=0)
        account(system, owner=3)
        browser.get("/auth/")
        assert all(step["done"] for step in captured[-1]["setup_steps"])
        client(system).get("/auth/")
        assert captured[-1]["setup_steps"] is None
    system.types[0].deducts_balance = False
    response = browser.get("/balances/adjust")
    assert response.status_code == 200 and '<select' not in response.text


def test_balance_table_order_and_year_column(system):
    from flask import template_rendered
    system.users[0].display_name = "Z Employee"
    system.users[3].display_name = "A Employee"
    z = account(system, 0)
    a = account(system, 3)
    captured = []
    def context(sender, template, context, **extra):
        captured.append(context)
    with template_rendered.connected_to(context, system.app):
        response = client(system, system.users[1]).get("/balances/")
    assert response.status_code == 200
    assert [row.id for row in captured[-1]["accounts"]] == [a.id, z.id]
    assert captured[-1]["year_map"][system.year.id] is system.year


@pytest.mark.parametrize("locale", ["ar", "en"])
@pytest.mark.parametrize("status", ["approved", "partially_cancelled", "cancelled"])
def test_leaves_taken_section_original_dates_links_and_read_only_access(system, monkeypatch, locale, status):
    a = account(system)
    key = uuid.uuid4()
    start, end = system.now, system.now+timedelta(hours=6)
    row = dict(id=key,kind="full_day",status=status,starts_on=date(2026,11,2),ends_on=date(2026,11,3),
               starts_at=start,ends_at=end,days=Decimal("2.0000"))
    calls = []
    def taken(target,page=1):
        assert target is a
        calls.append(page)
        return [row],page == 1
    monkeypatch.setattr(repo,"leaves_taken",taken)
    browser = client(system,system.users[1])
    browser.set_cookie("teamattendance_language",locale)
    before = len(system.commits)
    response = browser.get(f"/balances/accounts/{a.id}")
    assert response.status_code == 200 and calls == [1]
    assert 'id="leaves-taken"' in response.text and '02/11/2026' in response.text and '03/11/2026' in response.text
    assert f'/leave/{key}' in response.text and 'taken_page=2#leaves-taken' in response.text
    assert ("الإجازات المستخدمة" if locale == "ar" else "Leaves taken") in response.text
    listing = browser.get('/balances/')
    assert f'/balances/accounts/{a.id}#leaves-taken' in listing.text
    assert ("الرصيد المتبقي (بالأيام)" if locale == "ar" else "Remaining balance (days)") in listing.text
    assert len(system.commits) == before
    count = len(calls)
    assert client(system,system.users[3]).get(f'/balances/accounts/{a.id}').status_code == 403
    assert len(calls) == count
    assert browser.get(f'/balances/accounts/{a.id}?taken_page=bad').status_code == 400


def test_leaves_taken_hourly_note_and_empty_state(system, monkeypatch):
    a = account(system)
    start, end = system.now, system.now+timedelta(hours=2)
    row = dict(id=uuid.uuid4(),kind='hourly',status='approved',starts_on=date(2026,11,2),ends_on=date(2026,11,2),
               starts_at=start,ends_at=end,days=Decimal(0))
    monkeypatch.setattr(repo,'leaves_taken',lambda target,page=1: ([row],False))
    browser = client(system)
    browser.set_cookie('teamattendance_language','en')
    assert 'Hourly; no days deducted' in browser.get(f'/balances/accounts/{a.id}').text
    monkeypatch.setattr(repo,'leaves_taken',lambda target,page=1: ([],False))
    assert 'No approved leave for this year and type.' in browser.get(f'/balances/accounts/{a.id}').text


@pytest.mark.parametrize("role_index", [0, 1, 2])
@pytest.mark.parametrize("locale", ["ar", "en"])
def test_recent_leaves_balances_scope_and_mobile_labels(system, monkeypatch, role_index, locale):
    item = submit(system)
    item.requester = system.users[0]
    item.leave_type = system.types[0]
    seen = []
    def recent(owner, today):
        seen.append((owner, today))
        return [item]
    monkeypatch.setattr(store, "recent_leaves", recent)
    browser = client(system, system.users[role_index])
    browser.set_cookie("teamattendance_language", locale)
    page = browser.get("/balances/")
    assert page.status_code == 200
    assert seen == [(system.users[0].id if role_index == 0 else None, system.now.date())]
    assert 'id="recent-leaves-title"' in page.text and '02/11/2026' in page.text
    assert f'/leave/{item.id}' in page.text and 'data-label=' in page.text
    assert 'table mobile-cards' in page.text and 'colspan="7"' not in page.text
    assert not system.adjustments and not system.ledger


def test_recent_leaves_hourly_partial_and_empty_render(system, monkeypatch):
    item = submit(system, kind="hourly", start_time="10:00", end_time="12:00")
    item.requester, item.leave_type = system.users[0], system.types[0]
    item.status = "partially_cancelled"
    monkeypatch.setattr(store, "recent_leaves", lambda owner, today: [item])
    browser = client(system, system.users[1]); browser.set_cookie("teamattendance_language", "en")
    page = browser.get("/balances/")
    assert page.status_code == 200 and '10:00' in page.text and '12:00' in page.text
    assert '120 minutes' in page.text and 'Partly cancelled' in page.text
    monkeypatch.setattr(store, "recent_leaves", lambda owner, today: [])
    assert 'No recent or upcoming leaves.' in browser.get("/balances/").text


def test_recent_multiday_leave_and_card_headers_match(system, monkeypatch):
    from html.parser import HTMLParser
    item = submit(system, ends_on="2026-11-03")
    item.requester, item.leave_type = system.users[0], system.types[0]
    item.status = "partially_cancelled"
    monkeypatch.setattr(store, "recent_leaves", lambda owner, today: [item])
    browser = client(system, system.users[1]); browser.set_cookie("teamattendance_language", "en")
    page = browser.get("/balances/")
    assert page.status_code == 200
    section = page.text.split('id="recent-leaves-title"', 1)[1].split('</section>', 1)[0]
    assert '02/11/2026' in section and '03/11/2026' in section and '2 days' in section
    assert 'Partly cancelled' in section
    class Labels(HTMLParser):
        def __init__(self): super().__init__(); self.labels = []
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "td" and "data-label" in attrs: self.labels.append(attrs["data-label"])
    tags = Labels(); tags.feed(section)
    assert tags.labels == ['Employee', 'Type', 'From', 'To', 'Days or hours', 'Status', 'Details']
