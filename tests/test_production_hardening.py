"""Production wiring with mocked engines only; no dotenv, server or database."""
import json
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from flask import jsonify, request
from flask_wtf.csrf import generate_csrf
from sqlalchemy import event
from sqlalchemy.engine import Engine, URL
from sqlalchemy.exc import OperationalError

import config
from app import create_app
from app import production_maintenance as maintenance


@pytest.fixture
def factory(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Hardening tests must never connect or load dotenv")
    monkeypatch.setattr(config, "load_dotenv", forbidden)
    event.listen(Engine, "do_connect", forbidden)
    def make(**extra):
        return create_app(dict(TESTING=True, SECRET_KEY="offline-hardening-key",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:", **extra))
    yield make
    event.remove(Engine, "do_connect", forbidden)


@pytest.mark.parametrize("value,secure,warnings", [
    ("development",False,0), ("testing",False,0), ("production",True,0),
    ("prod",True,1), ("",True,1), ("unexpected",True,1)])
def test_app_env_fails_closed_without_loading_environment(monkeypatch, caplog, value, secure, warnings):
    monkeypatch.setattr(config, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("APP_ENV", value)
    monkeypatch.setenv("SECRET_KEY", "offline-config-key")
    monkeypatch.setenv("DATABASE_URL", "postgresql://synthetic.invalid/synthetic")
    settings = config.environment_config()
    assert settings["SESSION_COOKIE_SECURE"] is secure
    assert settings["REMEMBER_COOKIE_SECURE"] is secure
    assert len([r for r in caplog.records if "APP_ENV" in r.message]) == warnings


@pytest.mark.parametrize("value,expected", [(0,0),("0",0),("1",1),(2,2),
    ("bad",0),("-1",0),("1.5",0),(True,0),(None,0)])
def test_proxy_configuration(factory, caplog, value, expected):
    app = factory(TRUSTED_PROXY_HOPS=value)
    assert app.config["TRUSTED_PROXY_HOPS"] == expected
    assert len([r for r in caplog.records if "TRUSTED_PROXY_HOPS" in r.message]) == int(value in ("bad","-1","1.5",True,None))


@pytest.mark.parametrize("hops", [0,1])
def test_forwarded_headers_and_actual_websocket_origin_check(factory, monkeypatch, hops):
    from app import notifications
    app = factory(TRUSTED_PROXY_HOPS=hops)
    monkeypatch.setattr(notifications, "current_user", NS(is_authenticated=True,id="synthetic"))
    monkeypatch.setattr(notifications, "validate_csrf", lambda token: None)
    monkeypatch.setattr(notifications, "db", NS(session=NS(remove=lambda:None)))
    monkeypatch.setattr(notifications.auth_store, "get_user", lambda key:None)
    @app.get("/proxy-check")
    def probe():
        received = []
        ws = NS(close=lambda:None,receive=lambda **kw:(received.append(True),json.dumps({"csrf_token":"synthetic"}))[1])
        notifications.socket_stream(ws)
        return jsonify(origin_accepted=bool(received), scheme=request.scheme,host=request.host,
                       prefix=request.script_root,remote=request.remote_addr)
    response = app.test_client().get("/proxy-check", base_url="http://internal.invalid",headers={
        "Origin":"https://team.example.invalid", "X-Forwarded-Proto":"https",
        "X-Forwarded-Host":"team.example.invalid", "X-Forwarded-Prefix":"/team",
        "X-Forwarded-For":"198.51.100.10"})
    data = response.json
    assert data["origin_accepted"] is bool(hops)
    assert data["scheme"] == ("https" if hops else "http")
    assert data["host"] == ("team.example.invalid" if hops else "internal.invalid")
    assert data["prefix"] == ("/team" if hops else "")
    assert data["remote"] == ("198.51.100.10" if hops else "127.0.0.1")
    bad = app.test_client().get("/proxy-check",base_url="https://team.example.invalid",
        headers={"Origin":"https://evil.invalid"})
    assert not bad.json["origin_accepted"]


def test_https_csrf_same_origin_referer_required_and_policy(factory):
    app = factory(WTF_CSRF_SSL_STRICT=True)
    @app.route("/form-check", methods=["GET","POST"])
    def form_check():
        return jsonify(csrf_token=generate_csrf())
    browser = app.test_client()
    response = browser.get("/form-check",base_url="https://team.example.invalid")
    assert response.headers["Referrer-Policy"] == "same-origin"
    data = {"csrf_token":response.json["csrf_token"]}
    assert browser.post("/form-check",base_url="https://team.example.invalid",data=data,
        headers={"Referer":"https://team.example.invalid/form-check"}).status_code == 200
    assert browser.post("/form-check",base_url="https://team.example.invalid",data=data,
        headers={"Referer":"https://evil.invalid/form-check"}).status_code == 400
    assert browser.post("/form-check",base_url="https://team.example.invalid",data=data).status_code == 400
    assert browser.post("/form-check",base_url="https://team.example.invalid",
        headers={"Referer":"https://team.example.invalid/form-check"}).status_code == 400


@pytest.fixture
def cli(factory, monkeypatch):
    app = factory()
    connection = Mock()
    connection.__enter__ = Mock(return_value=connection)
    connection.__exit__ = Mock(return_value=False)
    connection.begin.return_value.__enter__ = Mock()
    connection.begin.return_value.__exit__ = Mock(return_value=False)
    engine = NS(url=URL.create("postgresql",host="database.invalid",port=5432,database="application"),
                dialect=NS(name="postgresql"),connect=Mock(return_value=connection))
    connection.scalar.return_value = "application"
    session = NS(rollback=Mock())
    monkeypatch.setattr(maintenance,"db",NS(engine=engine,session=session))
    monkeypatch.setattr(maintenance,"sys",NS(stdin=NS(isatty=lambda:True)))
    inspect = Mock(return_value="current")
    run = Mock(return_value={"automatic_checkouts":2,"needs_review":3})
    monkeypatch.setattr(maintenance,"inspect_state",inspect)
    monkeypatch.setattr(maintenance.services,"maintenance",run)
    return NS(app=app,runner=app.test_cli_runner(),engine=engine,connection=connection,
              session=session,inspect=inspect,run=run)


def test_production_maintenance_refuses_test_target_before_connect(cli):
    cli.engine.url = cli.engine.url.set(database="teamattendance_test_forbidden")
    result = cli.runner.invoke(args=["attendance-maintenance-prod","--yes"])
    assert result.exit_code != 0
    cli.engine.connect.assert_not_called(); cli.run.assert_not_called()


def test_production_maintenance_unattended_requires_yes(cli, monkeypatch):
    monkeypatch.setattr(maintenance.sys.stdin,"isatty",lambda:False)
    result = cli.runner.invoke(args=["attendance-maintenance-prod"], input="y\n")
    assert result.exit_code != 0 and "--yes" in result.output
    cli.engine.connect.assert_not_called(); cli.run.assert_not_called()


@pytest.mark.parametrize("decision", ["n\n", ""])
def test_production_maintenance_requires_confirmation_or_yes(cli, decision):
    result = cli.runner.invoke(args=["attendance-maintenance-prod"],input=decision)
    assert result.exit_code != 0
    cli.engine.connect.assert_not_called(); cli.run.assert_not_called()


@pytest.mark.parametrize("decision", ["confirm", "flag"])
def test_production_maintenance_checks_head_then_runs_once_and_reports(cli, decision, caplog):
    caplog.set_level("INFO")
    result = cli.runner.invoke(args=["attendance-maintenance-prod"]+(["--yes"] if decision=="flag" else []),
                               input="y\n" if decision=="confirm" else None)
    assert result.exit_code == 0, result.output
    cli.inspect.assert_called_once_with(cli.connection); cli.run.assert_called_once()
    assert str(cli.connection.execute.call_args_list[0].args[0]) == "SET TRANSACTION READ ONLY"
    dates, now = cli.run.call_args.args
    assert len(dates)==2 and (dates[1]-dates[0]).days==1
    assert "automatic_checkouts=2; needs_review=3" in result.output
    assert "attendance_maintenance_prod_completed" in caplog.text
    cli.session.rollback.assert_not_called()


@pytest.mark.parametrize("problem", ["head", "identity", "failure"])
def test_production_maintenance_stops_on_preflight_or_sanitized_failure(cli, caplog, problem):
    if problem == "head": cli.inspect.return_value = "upgrade"
    if problem == "identity": cli.connection.scalar.return_value = "teamattendance_test_other"
    if problem == "failure":
        cli.run.side_effect = OperationalError("secret-statement", {"secret":"private"},
            NS(pgcode="08006"))
    result = cli.runner.invoke(args=["attendance-maintenance-prod","--yes"])
    assert result.exit_code != 0
    assert "secret-statement" not in result.output+caplog.text and "private" not in result.output+caplog.text
    if problem == "failure":
        cli.session.rollback.assert_called_once()
        assert "stage=attendance_maintenance" in caplog.text and "sqlstate=08006" in caplog.text
    else: cli.run.assert_not_called()
