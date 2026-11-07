"""Real transactions only via a fresh-resource receipt. No deletion or rollback cleanup.

Committed synthetic rows/files are retained. Rollback is tested as application behavior,
never used to reset a fixture. No dotenv, default app factory or production configuration.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from itertools import count
from threading import Barrier
from types import SimpleNamespace
import secrets
import uuid

from PIL import Image
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError
from werkzeug.datastructures import FileStorage

from app import models as m
from app.extensions import db
from app.local_maintenance import verify_local_target, run_local_maintenance
from app.local_postgres import snapshot, verify_disposable
from app.leave import services, decisions, store, cancellations, cancellation_store, finance, finance_store
from app.documents import services as documents, storage
from app.notifications import services as notifications
from app.attendance import services as attendance, store as attendance_store, rules
from scripts import validate_leave_postgresql as runner

pytestmark = pytest.mark.skipif(runner.RUN_CONTEXT is None,
    reason="Requires this process to provision NEW isolated resources through validate_leave_postgresql")


def user(role,now):
    key = uuid.uuid4()
    result = m.User(id=key,role=role,status="active",display_name="Synthetic "+role,
        email_normalized=key.hex+"@example.invalid",
        session_version=1,must_change_password=False,created_at=now)
    result.set_password(secrets.token_urlsafe(32))
    return result


@pytest.fixture(scope="module")
def leave_database():
    receipt = runner.RUN_CONTEXT
    if receipt is not None and receipt.get("mode") == "verified_existing_focused":
        from scripts.leave_postgresql_reuse import DATABASE, ROLE, NOW, login_identity
        assert receipt["test"] == runner.FOCUSED_TEST
        receipt["lifecycle"].assert_active(receipt["run_id"])
        app,engine,url = receipt["app"],receipt["engine"],receipt["url"]
        assert (url.host,url.port,url.database,url.username) == ("127.0.0.1",5432,DATABASE,ROLE)
        with engine.connect() as c:
            login_identity(c)
            verify_disposable(c,url,expected=receipt["inventory"])
            runner.verify_privileges(c)
        return SimpleNamespace(app=app,engine=engine,url=url,ids=receipt["ids"],now=NOW,index=count())
    assert receipt is not None and set(receipt["resource_status"].values()) == {"confirmed_completed"}
    app,engine,url = receipt["app"],receipt["engine"],receipt["url"]
    assert url.host == "127.0.0.1" and url.port == 5432
    with engine.connect() as c:
        verify_disposable(c,url,expected=receipt["inventory"])
        runner.verify_privileges(c)
        for table in db.metadata.tables.values():
            assert c.scalar(sa.select(sa.func.count()).select_from(table)) == 0
    now = datetime(2030,1,1,5,tzinfo=timezone.utc)
    with app.app_context():
        verify_local_target()
        leader,director = user("team_leader",now-timedelta(days=10000)),user("director",now-timedelta(days=10000))
        db.session.add_all([leader,director]); db.session.flush()
        annual = m.LeaveType(id=uuid.uuid4(),code="synthetic_annual",name="Synthetic annual",deducts_balance=True,
            is_annual=True,is_sick=False,requires_medical_document=False,is_active=True,created_by_id=leader.id)
        medical = m.LeaveType(id=uuid.uuid4(),code="synthetic_medical",name="Synthetic medical",deducts_balance=True,
            is_annual=False,is_sick=True,requires_medical_document=True,is_active=True,created_by_id=leader.id)
        year = m.LeaveYear(id=uuid.uuid4(),code="synthetic2030",starts_on=date(2030,1,1),ends_on=date(2030,12,31),
            status="open",created_by_id=leader.id,reason="Synthetic validation year")
        db.session.add_all([annual,medical,year,m.ScheduleRule(id=uuid.uuid4(),effective_from=date(2000,1,1),
            start_local=time(10),end_local=time(16),created_by_id=leader.id,reason="Synthetic schedule")])
        db.session.commit()
        ids = dict(leader=leader.id,director=director.id,type=annual.id,medical=medical.id,year=year.id)
    with engine.connect() as c: receipt["inventory"] = snapshot(c,url)
    return SimpleNamespace(app=app,engine=engine,url=url,ids=ids,now=now,index=count())


@pytest.fixture
def case(leave_database):
    s = leave_database
    if runner.RUN_CONTEXT.get("mode") == "verified_existing_focused":
        runner.RUN_CONTEXT["lifecycle"].assert_active(runner.RUN_CONTEXT["run_id"])
    with s.engine.connect() as c:
        verify_disposable(c,s.url,expected=runner.RUN_CONTEXT["inventory"])
        runner.verify_privileges(c)
    with s.app.app_context():
        verify_local_target()
        employee = user("employee",s.now-timedelta(days=10000))
        db.session.add(employee); db.session.flush()
        a = m.LeaveAccount(id=uuid.uuid4(),user_id=employee.id,leave_type_id=s.ids["type"],leave_year_id=s.ids["year"])
        db.session.add(a); db.session.flush()
        # This arbitrary amount is synthetic test input, not an entitlement policy.
        db.session.add(m.LeaveLedgerEntry(id=uuid.uuid4(),operation_id=uuid.uuid4(),account_id=a.id,
            entry_type="grant",days_delta=Decimal(20),actor_id=s.ids["leader"],reason="Synthetic fixture only",effective_at=s.now))
        db.session.commit()
        local = SimpleNamespace(**vars(s),employee=employee.id,account=a.id,
            day=date(2030,1,6)+timedelta(days=7*next(s.index)))
    try:
        yield local
    finally:
        # Read-only receipt update; remove() rolls back only an unfinished failed operation.
        with s.app.app_context(): db.session.remove()
        with s.engine.connect() as c:
            verify_disposable(c,s.url)
            runner.verify_privileges(c)
            runner.RUN_CONTEXT["inventory"] = snapshot(c,s.url)


def invoke(s,fn):
    with s.app.app_context():
        verify_local_target()
        runner.verify_privileges(db.session.connection())
        try: return fn()
        except Exception:
            db.session.rollback()
            raise


def pair(s,functions):
    gate = Barrier(2,timeout=15)
    def worker(index):
        with s.app.app_context():
            verify_local_target()
            runner.verify_privileges(db.session.connection())
            # Keep two independently checked-out connections/transactions across the barrier.
            pid = db.session.scalar(sa.text("SELECT pg_backend_pid()"))
            gate.wait()
            try: return pid,"ok",functions[index]()
            except services.LeaveError as e:
                db.session.rollback()
                return pid,"rejected",e.status
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker,i) for i in range(2)]
        result = [f.result(timeout=45) for f in futures]
    assert result[0][0] != result[1][0],"Concurrency requires distinct PostgreSQL backends"
    return result


def one_winner(results):
    assert sorted(r[1] for r in results) == ["ok","rejected"]
    assert next(r[2] for r in results if r[1] == "rejected") == 409
    return next(r[2] for r in results if r[1] == "ok")


def payload(s,kind="full_day",**changes):
    return dict(leave_type_id=str(s.ids["type"]),kind=kind,starts_on=s.day.isoformat(),ends_on=s.day.isoformat(),
        start_time="10:00" if kind == "hourly" else "",end_time="11:00" if kind == "hourly" else "",
        reason="Synthetic leave",**changes)


def create(s,kind="full_day",owner=None,type_id=None):
    data = payload(s,kind)
    if type_id: data["leave_type_id"] = str(type_id)
    return invoke(s,lambda: services.submit(owner or s.employee,1,data,uuid.uuid4(),s.now).id)


def request_state(s,key):
    def read():
        item = store.get_request(key)
        return dict(status=item.status,revision=item.revision,kind=item.kind,policy=deepcopy(item.policy_snapshot),
            review=item.attendance_review_required,segments=[(x.id,x.status,x.kind,x.day_quantity) for x in item.segments])
    return invoke(s,read)


def balance(s,account=None): return invoke(s,lambda: store.balance(finance_store.account(account or s.account)))


def approval(s,key,revision=1,decision="approved",actor=None):
    return decisions.decide(actor or s.ids["leader"],1,key,revision,decision,"Synthetic decision",False,"",s.now).id


def approve(s,key): return invoke(s,lambda: approval(s,key))


def ledger(s,kind=None):
    def read():
        query = sa.select(m.LeaveLedgerEntry).where(m.LeaveLedgerEntry.account_id == s.account)
        if kind: query = query.where(m.LeaveLedgerEntry.entry_type == kind)
        return [(e.id,e.days_delta,e.adjustment_id,e.reverses_entry_id) for e in db.session.scalars(query)]
    return invoke(s,read)


def notification_count(s,key,kind):
    return invoke(s,lambda: db.session.scalar(sa.select(sa.func.count()).select_from(m.Notification)
        .where(m.Notification.entity_id == key,m.Notification.notification_type == kind)))


class InjectedFailure(RuntimeError): pass


@contextmanager
def fail_commit(nth=1,probe=None):
    session = db.session()
    seen = {"commits":0,"fired":False}
    def failure(current):
        seen["commits"] += 1
        if seen["commits"] == nth:
            current.flush()  # Actual INSERTs/UPDATEs, constraints and triggers run before failure.
            if probe: probe(current)
            seen["fired"] = True
            raise InjectedFailure("Synthetic pre-commit failure")
    sa.event.listen(session,"before_commit",failure)
    try: yield seen
    finally: sa.event.remove(session,"before_commit",failure)


def cancel(s,key,requested="1",start="",end=""):
    return invoke(s,lambda: cancellations.request(s.employee,1,key,store.get_request(key).revision,
        str(store.get_request(key).segments[0].id),start,end,requested,"","Synthetic cancellation",s.now).id)


def cancellation_decision(s,key,cancel_id,days="1",now=None,proof=""):
    item = store.get_request(key)
    rows = cancellation_store.segments(cancel_id)
    return cancellations.decide(s.ids["leader"],1,cancel_id,item.revision,"approved",
        {str(row.id):days for row in rows},{str(row.id):proof for row in rows},bool(proof),"Synthetic review",now or s.now).id


def adjustment(s,delta="2",expected=None,operation=None,owner=None,account_id=None,closed=False,now=None):
    a = finance_store.account(account_id or s.account)
    return finance.propose(s.ids["leader"],1,owner or s.employee,a.leave_type_id,a.leave_year_id,delta,
        "Synthetic adjustment","Synthetic reference",expected or finance.account_state(a),operation or uuid.uuid4(),
        False,closed,now or s.now).id


def png():
    output = BytesIO()
    Image.new("RGB",(8,8),(100,120,140)).save(output,format="PNG")
    return output.getvalue()


def test_schema_head_and_deferrable_foreign_key(case):
    def check():
        assert runner.foundation.verify_actual_schema(case.engine,case.url)["migration"] == "0002_defer_leave_request_fk"
        row = db.session.execute(sa.text("""SELECT condeferrable,condeferred,confdeltype,
            confupdtype FROM pg_constraint
            WHERE conrelid='team_attendance.leave_segments'::regclass
            AND conname='fk_leave_segments_request_identity'""")).one()
        assert row[0] is True and row[1] is False and row[2] == "r"
        assert row[3] == "a"
        fk = next(f for f in sa.inspect(db.session.connection()).get_foreign_keys("leave_segments",schema="team_attendance")
            if f["name"] == "fk_leave_segments_request_identity")
        assert fk["constrained_columns"] == ["request_id","user_id","kind"]
        assert fk["referred_columns"] == ["id","requester_id","kind"]
        assert fk["referred_schema"] == "team_attendance" and fk["referred_table"] == "leave_requests"
    invoke(case,check)


@pytest.mark.parametrize("kinds",[("full_day","full_day"),("full_day","hourly"),("hourly","hourly")])
def test_concurrent_overlapping_creation_one_winner(case,kinds):
    functions = [lambda kind=k: services.submit(case.employee,1,payload(case,kind),uuid.uuid4(),case.now).id for k in kinds]
    key = one_winner(pair(case,functions))
    assert request_state(case,key)["status"] == "pending"
    assert invoke(case,lambda: db.session.scalar(sa.select(sa.func.count()).select_from(m.LeaveRequest)
        .where(m.LeaveRequest.requester_id == case.employee))) == 1
    assert notification_count(case,key,"leave_submitted") == 1


def test_concurrent_disjoint_hourly_same_day_still_one_period(case):
    a,b = payload(case,"hourly"),payload(case,"hourly")
    b.update(start_time="12:00",end_time="13:00")
    one_winner(pair(case,[lambda d=d: services.submit(case.employee,1,d,uuid.uuid4(),case.now).id for d in (a,b)]))


def test_concurrent_pending_edits_respect_revision(case):
    key = create(case)
    one_winner(pair(case,[lambda: services.edit(case.employee,1,key,1,payload(case),"Synthetic edit",case.now).id]*2))
    assert request_state(case,key)["revision"] == 2


def test_concurrent_withdrawal_and_edit_one_winner(case):
    key = create(case)
    one_winner(pair(case,[lambda: services.withdraw(case.employee,1,key,1,"Synthetic withdrawal",case.now).id,
        lambda: services.edit(case.employee,1,key,1,payload(case),"Synthetic edit",case.now).id]))
    assert request_state(case,key)["revision"] == 2


def test_type_changes_keep_all_segment_ids_and_no_orphans(case):
    data = payload(case); data["ends_on"] = (case.day+timedelta(days=1)).isoformat()
    key = invoke(case,lambda: services.submit(case.employee,1,data,uuid.uuid4(),case.now).id)
    original = {x[0] for x in request_state(case,key)["segments"]}
    invoke(case,lambda: services.edit(case.employee,1,key,1,payload(case,"hourly"),"daily to hourly",case.now).id)
    state = request_state(case,key)
    assert state["kind"] == "hourly" and {x[0] for x in state["segments"]} == original
    assert all(x[2] == "hourly" for x in state["segments"]) and any(x[1] == "withdrawn" for x in state["segments"])
    invoke(case,lambda: services.edit(case.employee,1,key,2,payload(case),"hourly to daily",case.now).id)
    state = request_state(case,key)
    assert state["kind"] == "full_day" and {x[0] for x in state["segments"]} == original
    assert len(state["policy"]["draft_history"]) == 2
    def check():
        assert db.session.scalar(sa.select(sa.func.count()).select_from(m.LeaveSegment).outerjoin(m.LeaveRequest,
            m.LeaveRequest.id == m.LeaveSegment.request_id).where(m.LeaveRequest.id.is_(None))) == 0
    invoke(case,check)


def test_type_change_failure_rolls_back_all_rows(case):
    key = create(case)
    before = request_state(case,key)
    def fail():
        with fail_commit() as seen:
            with pytest.raises(InjectedFailure):
                services.edit(case.employee,1,key,1,payload(case,"hourly"),"Synthetic change",case.now)
            assert seen["fired"]
            db.session.rollback()
    invoke(case,fail)
    assert request_state(case,key) == before


def test_constraint_is_initially_immediate(case):
    key = create(case)
    def check():
        with pytest.raises(IntegrityError):
            db.session.execute(sa.update(m.LeaveRequest).where(m.LeaveRequest.id == key).values(kind="hourly"))
        db.session.rollback()
    invoke(case,check)
    assert request_state(case,key)["kind"] == "full_day"


def test_concurrent_approval_deducts_and_notifies_once(case):
    key = create(case)
    one_winner(pair(case,[lambda: approval(case,key)]*2))
    assert balance(case) == 19 and len(ledger(case,"deduction")) == 1
    assert notification_count(case,key,"leave_approved") == 1


def test_concurrent_distinct_approvals_cannot_overspend_shared_balance(case):
    invoke(case,lambda: adjustment(case,delta="-19"))
    first = create(case)
    data = payload(case)
    data.update(starts_on=(case.day+timedelta(days=1)).isoformat(),ends_on=(case.day+timedelta(days=1)).isoformat())
    second = invoke(case,lambda: services.submit(case.employee,1,data,uuid.uuid4(),case.now).id)
    one_winner(pair(case,[lambda key=k: approval(case,key) for k in (first,second)]))
    assert balance(case) == 0 and len(ledger(case,"deduction")) == 1
    assert sorted(request_state(case,k)["status"] for k in (first,second)) == ["approved","pending"]


def test_negative_balance_requires_explicit_leader_authorization(case):
    invoke(case,lambda: adjustment(case,delta="-20"))
    key = create(case)
    with pytest.raises(services.LeaveError): approve(case,key)
    assert request_state(case,key)["status"] == "pending" and not ledger(case,"deduction")
    invoke(case,lambda: decisions.decide(case.ids["leader"],1,key,1,"approved","Synthetic approval",True,
        "Synthetic negative authorization",case.now))
    assert balance(case) == -1
    assert invoke(case,lambda: store.get_request(key).negative_balance_approved_by_id) == case.ids["leader"]


def test_leader_leave_cannot_self_approve_director_decides(case):
    key = create(case,owner=case.ids["leader"])
    with pytest.raises(services.LeaveError): invoke(case,lambda: approval(case,key))
    def decide():
        a = store.account(case.ids["leader"],case.ids["type"],case.ids["year"])
        negative = store.balance(a)<1
        decisions.decide(case.ids["director"],1,key,1,"approved","Synthetic director approval",negative,
            "Synthetic director negative authorization" if negative else "",case.now)
        assert store.get_request(key).reviewed_by_id == case.ids["director"]
    invoke(case,decide)


def test_approval_failure_rolls_back_request_balance_audit_and_notification(case):
    key = create(case)
    before = request_state(case,key)
    def fail():
        def probe(session):
            assert session.scalar(sa.select(sa.func.count()).select_from(m.LeaveLedgerEntry)
                .where(m.LeaveLedgerEntry.account_id == case.account,m.LeaveLedgerEntry.entry_type == "deduction")) == 1
        with fail_commit(probe=probe) as seen:
            with pytest.raises(InjectedFailure): approval(case,key)
            assert seen["fired"]
            db.session.rollback()
    invoke(case,fail)
    assert request_state(case,key) == before and balance(case) == 20 and not ledger(case,"deduction")
    assert notification_count(case,key,"leave_approved") == 0
    assert invoke(case,lambda: db.session.scalar(sa.select(sa.func.count()).select_from(m.AuditLog)
        .where(m.AuditLog.entity_id == key,m.AuditLog.action == "leave_request_approved"))) == 0
    approve(case,key)
    assert balance(case) == 19 and notification_count(case,key,"leave_approved") == 1


def test_rejection_no_deduction(case):
    key = create(case)
    invoke(case,lambda: approval(case,key,decision="rejected"))
    assert balance(case) == 20 and not ledger(case,"deduction")
    assert notification_count(case,key,"leave_rejected") == 1


def test_ledger_update_trigger_rejects_real_update(case):
    key = create(case); approve(case,key)
    entry = ledger(case,"deduction")[0]
    def check():
        with pytest.raises(DBAPIError) as error:
            db.session.execute(sa.update(m.LeaveLedgerEntry).where(m.LeaveLedgerEntry.id == entry[0]).values(days_delta=-2))
        assert error.value.orig.pgcode == "P0001"
        db.session.rollback()
    invoke(case,check)
    assert ledger(case,"deduction") == [entry] and balance(case) == 19


def test_concurrent_cancellation_decisions_restore_once(case):
    key = create(case); approve(case,key)
    cancel_id = cancel(case,key)
    # Both submit the same displayed revision, not a refreshed revision after waiting.
    revision = request_state(case,key)["revision"]
    def decide():
        rows = cancellation_store.segments(cancel_id)
        return cancellations.decide(case.ids["leader"],1,cancel_id,revision,"approved",
            {str(x.id):"1" for x in rows},{str(x.id):"" for x in rows},False,"Synthetic decision",case.now).id
    one_winner(pair(case,[decide]*2))
    assert balance(case) == 20 and len(ledger(case,"restoration")) == 1


@pytest.mark.parametrize("days",["1","0.3750"])
def test_full_and_partial_restoration_amounts(case,days):
    key = create(case); approve(case,key)
    cancel_id = cancel(case,key,requested=days)
    invoke(case,lambda: cancellation_decision(case,key,cancel_id,days))
    assert balance(case) == Decimal(19)+Decimal(days)
    assert ledger(case,"restoration")[0][1] == Decimal(days)
    with pytest.raises(services.LeaveError): invoke(case,lambda: cancellation_decision(case,key,cancel_id,days))
    assert len(ledger(case,"restoration")) == 1


def test_restoration_never_exceeds_remaining_original_deduction(case):
    key = create(case); approve(case,key)
    start = case.day.isoformat()+"T10:00"
    mid = case.day.isoformat()+"T13:00"
    end = case.day.isoformat()+"T16:00"
    first = cancel(case,key,requested="0.75",start=start,end=mid)
    invoke(case,lambda: cancellation_decision(case,key,first,"0.75"))
    with pytest.raises(services.LeaveError): cancel(case,key,requested="0.50",start=mid,end=end)
    second = cancel(case,key,requested="0.25",start=mid,end=end)
    invoke(case,lambda: cancellation_decision(case,key,second,"0.25"))
    assert balance(case) == 20 and sum(x[1] for x in ledger(case,"restoration")) == 1


def test_hourly_cancellation_never_restores_days(case):
    key = create(case,"hourly"); approve(case,key)
    cancel_id = cancel(case,key,requested="0")
    invoke(case,lambda: cancellation_decision(case,key,cancel_id,"0"))
    assert balance(case) == 20 and not ledger(case,"restoration") and not ledger(case,"deduction")


def test_cancellation_failure_rolls_back_request_cancellation_and_ledger(case):
    key = create(case); approve(case,key)
    cancel_id = cancel(case,key)
    before = request_state(case,key)
    def fail():
        with fail_commit() as seen:
            with pytest.raises(InjectedFailure): cancellation_decision(case,key,cancel_id)
            assert seen["fired"]
            db.session.rollback()
    invoke(case,fail)
    assert request_state(case,key) == before and balance(case) == 19 and not ledger(case,"restoration")
    assert invoke(case,lambda: cancellation_store.get(cancel_id).status) == "pending"
    assert notification_count(case,key,"leave_cancellation_approved") == 0
    invoke(case,lambda: cancellation_decision(case,key,cancel_id))
    assert balance(case) == 20 and notification_count(case,key,"leave_cancellation_approved") == 1


def test_concurrent_adjustment_stale_form_rejected_then_safe_retry(case):
    expected = invoke(case,lambda: finance.account_state(finance_store.account(case.account)))
    one_winner(pair(case,[lambda: adjustment(case,expected=expected)]*2))
    assert balance(case) == 22 and len(ledger(case,"adjustment")) == 1
    invoke(case,lambda: adjustment(case))
    assert balance(case) == 24 and len(ledger(case,"adjustment")) == 2


def test_duplicate_adjustment_operation_rejected(case):
    operation = uuid.uuid4()
    invoke(case,lambda: adjustment(case,operation=operation))
    with pytest.raises(services.LeaveError): invoke(case,lambda: adjustment(case,operation=operation))
    assert balance(case) == 22 and len(ledger(case,"adjustment")) == 1


def test_leader_adjustment_only_director_approval_and_no_duplicate(case):
    def prepare():
        account = store.account(case.ids["leader"],case.ids["type"],case.ids["year"],True)
        if account is None:
            account = m.LeaveAccount(id=uuid.uuid4(),user_id=case.ids["leader"],leave_type_id=case.ids["type"],leave_year_id=case.ids["year"])
            db.session.add(account); db.session.commit()
        return account.id
    account_id = invoke(case,prepare)
    before = balance(case,account_id)
    key = invoke(case,lambda: adjustment(case,owner=case.ids["leader"],account_id=account_id))
    expected = invoke(case,lambda: finance.adjustment_state(finance_store.adjustment(key)))
    def decision(actor):
        return finance.decide_adjustment(actor,1,key,expected,"approved","Director decision",False,False,case.now).id
    with pytest.raises(services.LeaveError): invoke(case,lambda: decision(case.ids["leader"]))
    one_winner(pair(case,[lambda: decision(case.ids["director"])]*2))
    assert balance(case,account_id) == before+2


def test_adjustment_compensating_entry_is_immutable(case):
    invoke(case,lambda: adjustment(case))
    entry = ledger(case,"adjustment")[0]
    def check():
        with pytest.raises(DBAPIError):
            db.session.execute(sa.update(m.LeaveLedgerEntry).where(m.LeaveLedgerEntry.id == entry[0]).values(reason="changed"))
        db.session.rollback()
    invoke(case,check)
    assert ledger(case,"adjustment") == [entry] and balance(case) == 22


def test_adjustment_failure_rolls_back_all_financial_state(case):
    def fail():
        with fail_commit() as seen:
            with pytest.raises(InjectedFailure): adjustment(case)
            assert seen["fired"]
            db.session.rollback()
    invoke(case,fail)
    assert balance(case) == 20 and not ledger(case,"adjustment")
    assert invoke(case,lambda: finance_store.adjustments(case.account)) == []


def close_original_year(s,key=None):
    """Use a separate synthetic year, never close the shared fixture year."""
    now = s.now+timedelta(days=400)
    year_id = key or s.ids["year"]
    y = finance_store.year(year_id)
    finance.close_year(s.ids["leader"],1,y.id,finance.close_state(y),"Synthetic closing",now)
    return now


def dedicated_year(s,number):
    """Unique historical year per closing scenario; no fixture resets."""
    def seed():
        y = m.LeaveYear(id=uuid.uuid4(),code="synthetic"+str(number),starts_on=date(number,1,1),ends_on=date(number,12,31),
            status="open",created_by_id=s.ids["leader"],reason="Synthetic historical year")
        db.session.add(y); db.session.commit()
        a = m.LeaveAccount(id=uuid.uuid4(),user_id=s.employee,leave_type_id=s.ids["type"],leave_year_id=y.id)
        db.session.add(a); db.session.flush()
        db.session.add(m.LeaveLedgerEntry(id=uuid.uuid4(),operation_id=uuid.uuid4(),account_id=a.id,entry_type="grant",
            days_delta=Decimal(10),actor_id=s.ids["leader"],reason="Synthetic fixture only",effective_at=rules.period(date(number,1,1),16)[0]))
        db.session.commit()
        return y.id,a.id
    year_id,a = invoke(s,seed)
    ids = {**s.ids,"year":year_id}
    day = date(number,6,1)
    while day.weekday() in (4,5): day += timedelta(days=1)
    return SimpleNamespace(**{**vars(s),"ids":ids,"account":a,"day":day,
        "now":datetime(number,1,1,0,tzinfo=timezone.utc)})


def test_year_close_blocks_normal_changes_retains_history_no_carryover(case):
    s = dedicated_year(case,2027)
    original = ledger(s)
    invoke(s,lambda: close_original_year(s))
    assert balance(s) == 10 and ledger(s) == original
    with pytest.raises(services.LeaveError): invoke(s,lambda: adjustment(s))
    assert invoke(s,lambda: len(finance_store.accounts(s.employee))) == 2
    assert balance(case) == 20  # No transfer to the shared new year.


def test_closed_year_explicit_correction_preserves_closing_summary(case):
    s = dedicated_year(case,2026)
    closing = invoke(s,lambda: close_original_year(s))
    invoke(s,lambda: adjustment(s,closed=True,now=closing+timedelta(days=1)))
    assert balance(s) == 12 and len(ledger(s)) == 2
    assert invoke(s,lambda: finance_store.account(s.account).final_balance_days) == 10
    assert balance(case) == 20


def test_closed_year_restoration_stops_for_manual_review(case):
    s = dedicated_year(case,2025)
    key = create(s); approve(s,key)
    closing = invoke(s,lambda: close_original_year(s))
    later = SimpleNamespace(**{**vars(s),"now":closing+timedelta(days=1)})
    cancel_id = invoke(later,lambda: cancellations.request(later.employee,1,key,store.get_request(key).revision,
        "all","","","1","Synthetic work proof","Synthetic cancellation",later.now).id)
    before = request_state(s,key)
    with pytest.raises(services.LeaveError):
        invoke(later,lambda: cancellation_decision(later,key,cancel_id,proof="Synthetic reviewed work evidence"))
    assert request_state(s,key) == before and balance(s) == 9 and not ledger(s,"restoration")
    assert invoke(s,lambda: cancellation_store.get(cancel_id).status) == "pending"


def test_new_year_opens_without_grants_or_carryover(case):
    def open_year():
        key = uuid.uuid4()
        y = finance.configure_year(case.ids["leader"],1,key,finance.digest([finance.year_basis(y) for y in finance_store.years()]),
            "Synthetic2031",date(2031,1,1),date(2031,12,31),"Synthetic year",case.now)
        finance.open_year(case.ids["leader"],1,y.id,finance.year_state(y),"Synthetic opening",case.now)
        assert finance_store.accounts(year_id=key) == []
    invoke(case,open_year)
    assert balance(case) == 20


def test_year_impact_preserves_original_calculation_and_compensates_explicitly(case):
    s = dedicated_year(case,2024)
    key = create(s); approve(s,key)
    before = request_state(s,key)
    def change():
        y = finance_store.year(s.ids["year"])
        finance.configure_year(s.ids["leader"],1,y.id,finance.year_state(y),y.code,y.starts_on,date(2024,5,1),"Synthetic year edit",s.now)
        r = next(r for r in finance_store.impacts() if r.request_id == key)
        assert r.status == "pending"
        finance.review_impact(s.ids["leader"],1,r.id,finance.impact_state(r,store.get_request(key)),"adjust","0.5",
            "Synthetic review","Synthetic reference",False,False,s.now)
    invoke(s,change)
    after = request_state(s,key)
    assert after["segments"] == before["segments"] and after["policy"]["year_config_history"]
    assert balance(s) == Decimal("9.5") and ledger(s,"deduction")[0][1] == -1


def test_medical_document_real_metadata_private_storage_and_permissions(case):
    key = create(case,type_id=case.ids["medical"])
    with pytest.raises(services.LeaveError): approve(case,key)
    def upload():
        d = documents.upload(case.employee,1,key,1,FileStorage(stream=BytesIO(png()),filename="certificate.png"),case.now)
        assert d.owner_id == d.uploaded_by_id == case.employee and d.size_bytes == len(png())
        assert d.content_type == "image/png" and d.delete_after == case.now+timedelta(days=30)
        assert len(d.storage_reference) == 32 and documents.available(d,store.get_request(key),case.now,True)
        return d.id
    doc_id = invoke(case,upload)
    for actor in (case.employee,case.ids["leader"],case.ids["director"]):
        assert invoke(case,lambda: documents.download(actor,1,doc_id,case.now)[0]) == png()
    outsider = invoke(case,lambda: db.session.scalar(sa.select(m.User.id).where(m.User.role == "employee",m.User.id != case.employee)))
    assert outsider is not None
    with pytest.raises(services.LeaveError): invoke(case,lambda: documents.download(outsider,1,doc_id,case.now))
    invoke(case,lambda: decisions.decide(case.ids["leader"],1,key,2,"approved","Synthetic medical",True,"Synthetic negative authorization",case.now))
    assert request_state(case,key)["status"] == "approved"
    assert invoke(case,lambda: db.session.scalar(sa.select(sa.func.count()).select_from(m.AuditLog)
        .where(m.AuditLog.entity_id == doc_id,m.AuditLog.action == "medical_downloaded"))) == 3


def test_medical_publish_failure_keeps_staged_metadata_but_blocks_approval(case):
    key = create(case,type_id=case.ids["medical"])
    def fail():
        with fail_commit(nth=2) as seen:
            with pytest.raises(InjectedFailure):
                documents.upload(case.employee,1,key,1,FileStorage(stream=BytesIO(png()),filename="test.png"),case.now)
            assert seen["fired"]
            db.session.rollback()
        d = db.session.scalar(sa.select(m.Document).where(m.Document.leave_request_id == key))
        assert d is not None and storage.read(d.storage_reference) == png()
        assert not documents.available(d,store.get_request(key),case.now,True)
    invoke(case,fail)
    assert request_state(case,key)["revision"] == 1
    with pytest.raises(services.LeaveError): approve(case,key)


def test_submission_notification_rolls_back_with_request(case):
    captured = []
    def fail():
        def probe(session):
            item = session.scalar(sa.select(m.LeaveRequest).where(m.LeaveRequest.requester_id == case.employee))
            captured.append(item.id)
            assert session.scalar(sa.select(sa.func.count()).select_from(m.Notification).where(m.Notification.entity_id == item.id)) == 1
        with fail_commit(probe=probe) as seen:
            with pytest.raises(InjectedFailure):
                services.submit(case.employee,1,payload(case),uuid.uuid4(),case.now)
            assert seen["fired"]
            db.session.rollback()
        assert db.session.scalar(sa.select(sa.func.count()).select_from(m.LeaveRequest)
            .where(m.LeaveRequest.requester_id == case.employee)) == 0
    invoke(case,fail)
    assert len(captured) == 1 and notification_count(case,captured[0],"leave_submitted") == 0


def test_notification_unique_event_and_read_ownership(case):
    key = create(case)
    def check():
        notice = db.session.scalar(sa.select(m.Notification).where(m.Notification.entity_id == key))
        assert notice.read_at is None
        with pytest.raises(services.LeaveError): notifications.mark_read(case.employee,1,notice.id,case.now)
        db.session.rollback()
        notice = db.session.scalar(sa.select(m.Notification).where(m.Notification.entity_id == key))
        notifications.mark_read(case.ids["leader"],1,notice.id,case.now)
        assert notice.read_at == case.now
        notifications.mark_read(case.ids["leader"],1,notice.id,case.now)
        item,actor = store.get_request(key),db.session.get(m.User,case.employee)
        with pytest.raises(IntegrityError):
            notifications.new_request(item,actor,case.now)
            db.session.commit()
        db.session.rollback()
    invoke(case,check)
    assert notification_count(case,key,"leave_submitted") == 1


def test_daily_approval_exempts_attendance_day_in_real_maintenance(case,monkeypatch):
    key = create(case); approve(case,key)
    effective = rules.period(case.day,16)[1]+timedelta(hours=1)
    monkeypatch.setattr(rules,"now_utc",lambda: effective)
    def check():
        assert attendance_store.approved_full_leave(case.employee,case.day)
        run_local_maintenance(case.day)
        assert attendance_store.record(case.employee,case.day) is None
    invoke(case,check)


def test_cancellation_preserves_attendance_evidence_and_persists_review_flag(case):
    key = create(case); approve(case,key)
    check_in = rules.period(case.day,16)[0]
    def seed():
        record = attendance.register(case.employee,1,"check_in",{"latitude":"30","longitude":"31",
            "reported_accuracy_m":"15","location_captured_at":check_in.isoformat()},"Synthetic Mobile",True,check_in)
        assert record.review_status == "not_required"
        return record.id
    record_id = invoke(case,seed)
    later = SimpleNamespace(**{**vars(case),"now":check_in+timedelta(hours=1)})
    cancel_id = invoke(later,lambda: cancellations.request(later.employee,1,key,store.get_request(key).revision,
        "all","","","0.5","Synthetic proof of work","Synthetic cancellation",later.now).id)
    invoke(later,lambda: cancellation_decision(later,key,cancel_id,"0.5",proof="Synthetic verified work"))
    def check():
        record = db.session.get(m.AttendanceRecord,record_id)
        assert record.check_in_at == check_in and record.check_out_at is None
        assert record.status == "open" and record.review_status == "pending"
        assert store.get_request(key).attendance_review_required
        events = db.session.scalars(sa.select(m.AttendanceEvent).where(m.AttendanceEvent.attendance_id == record_id)).all()
        assert len(events) == 1 and events[0].event_type == "check_in"
        assert events[0].latitude == 30 and events[0].longitude == 31 and events[0].reported_accuracy_m == 15
        assert events[0].effective_at == check_in
    invoke(case,check)
