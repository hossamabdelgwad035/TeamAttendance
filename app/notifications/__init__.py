"""Arabic inbox and same-origin, CSRF-authenticated WebSocket badge updates."""
from flask_babel import gettext as _, lazy_gettext as _l
import json
import time
from flask import Blueprint, abort, request, session, render_template, redirect, url_for, jsonify, current_app
from flask_login import current_user
from flask_wtf.csrf import validate_csrf, generate_csrf
from wtforms.validators import ValidationError
from flask_sock import Sock
from sqlalchemy.exc import SQLAlchemyError
from app.permissions import roles_required, ROLES
from app.auth import store as auth_store
from app.attendance.rules import now_utc
from app.leave import errors
from app.extensions import db
from . import services, store

notifications = Blueprint("notifications",__name__,url_prefix="/notifications")
TITLES = {"leave_submitted":_l('A new leave request needs your decision.'),"leave_approved":_l('Your leave request was approved.'),"leave_rejected":_l('Your leave request was rejected.')}
TITLES.update(leave_cancellation_approved=_l('Your leave cancellation was approved.'),leave_cancellation_rejected=_l('Your leave cancellation was rejected.'))
TITLES["leave_cancellation_requested"] = _l('A leave cancellation needs your decision.')


@notifications.after_request
def private(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@notifications.get("/")
@roles_required("employee","team_leader","director")
def index():
    try:
        page = int(request.args.get("page","1"))
        if not 1 <= page <= 1000000: raise ValueError
    except ValueError: abort(400)
    rows = store.inbox(current_user,now_utc(),page)
    return render_template("notifications.html",items=rows,page=page,titles=TITLES,
                           decision_ids=store.pending_decision_ids(current_user, rows),
                           cancellation_links=store.cancellation_links(rows))


@notifications.get("/count")
@roles_required("employee","team_leader","director")
def count():
    return jsonify(unread=store.unread(current_user,now_utc()))


@notifications.get("/socket-token")
@roles_required("employee","team_leader","director")
def socket_token():
    # Same-origin JSON, never a query-string token or an activity heartbeat.
    return jsonify(csrf_token=generate_csrf())


@notifications.post("/<uuid:key>/read")
@roles_required("employee","team_leader","director")
@errors
def read(key):
    if set(request.form) != {"csrf_token"} or len(request.form.getlist("csrf_token")) != 1: abort(400)
    services.mark_read(current_user.id,session["session_version"],key,now_utc())
    return redirect(url_for("notifications.index"))


def socket_session_valid(user,version,deadline):
    return bool(user and user.status == "active" and user.role in ROLES and not user.must_change_password
        and user.session_version == version and time.time() < deadline)


def socket_stream(ws):
    if not current_user.is_authenticated or request.headers.get("Origin") != request.host_url.rstrip("/"):
        ws.close(); return
    try:
        message = json.loads(ws.receive(timeout=10) or "null")
        if not isinstance(message,dict) or set(message) != {"csrf_token"}: raise ValueError
        validate_csrf(message["csrf_token"])
    except (ValueError,ValidationError,TypeError,RuntimeError):
        ws.close(); return
    key,version = current_user.id,session.get("session_version")
    deadline = session.get("last_activity",0)+current_app.permanent_session_lifetime.total_seconds()
    previous = None
    try:
        while True:
            # A fresh session each cycle prevents cached role/version data and long transactions.
            db.session.remove()
            user = auth_store.get_user(str(key))
            if not socket_session_valid(user,version,deadline): break
            count = store.unread(user,now_utc())
            db.session.rollback()
            if count != previous:
                ws.send(json.dumps({"unread":count}))
                previous = count
            if ws.receive(timeout=1) is not None: break
    except (SQLAlchemyError,ConnectionError,RuntimeError):
        pass
    finally:
        try:
            db.session.remove()
        except SQLAlchemyError:
            pass
        try:
            ws.close()
        except RuntimeError:
            pass


def register_socket(app):
    app.config.setdefault("SOCK_SERVER_OPTIONS",{"ping_interval":25,"max_message_size":2048})
    sock = Sock(app)
    sock.route("/notifications/socket")(socket_stream)
