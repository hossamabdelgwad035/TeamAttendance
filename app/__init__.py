"""TeamAttendance application factory."""
from flask_babel import gettext as _, lazy_gettext as _l
from datetime import timedelta
import re
from flask import Flask, jsonify, render_template, request, make_response
from flask_wtf.csrf import CSRFError
from sqlalchemy.exc import SQLAlchemyError
from config import environment_config, trusted_proxy_hops
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.exceptions import HTTPException
from .extensions import csrf, db, login_manager, migrate


def create_app(test_config=None, *, local_maintenance=False):
    app = Flask(__name__)
    app.config.from_mapping(
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
        SESSION_REFRESH_EACH_REQUEST=True,
    )
    if local_maintenance:
        from .local_maintenance import LocalMaintenanceError, ERROR, local_settings
        if test_config is not None:
            raise LocalMaintenanceError(ERROR)
        app.config.from_mapping(local_settings())
    elif test_config is None:
        app.config.from_mapping(environment_config())
    else:
        # Tests never load the production environment or database.
        app.config.from_mapping(test_config)
        if not app.testing:
            raise RuntimeError("Explicit configuration is reserved for isolated tests.")
        if str(app.config.get("SQLALCHEMY_DATABASE_URI")) != "sqlite:///:memory:":
            raise RuntimeError("Tests require an isolated in-memory database.")
    if not app.secret_key:
        raise RuntimeError("SECRET_KEY is required.")
    hops = trusted_proxy_hops(app.config.get("TRUSTED_PROXY_HOPS", 0))
    app.config["TRUSTED_PROXY_HOPS"] = hops
    if hops:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops, x_proto=hops,
                               x_host=hops, x_prefix=hops, x_port=0)

    @app.after_request
    def form_referrer_policy(response):
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Permissions-Policy", "geolocation=(self), camera=(), microphone=()")
        production = app.config.get("APP_ENV", "testing" if app.testing else "production") not in {"development", "testing"}
        if production and request.is_secure:
            response.headers.setdefault("Strict-Transport-Security", "max-age=15552000")
        return response

    def sanitized_exception_log(exc_info):
        error = exc_info[1]
        original = getattr(error, "orig", None)
        state = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
        safe_state = state if isinstance(state, str) and re.fullmatch(r"[A-Z0-9]{5}", state) else None
        module = function = line = None
        trace = error.__traceback__
        while trace is not None:
            name = trace.tb_frame.f_globals.get("__name__", "")
            if isinstance(name, str) and (name == "app" or name.startswith("app.")):
                module, function, line = name, trace.tb_frame.f_code.co_name, trace.tb_lineno
            trace = trace.tb_next
        app.logger.error("request_failed exception_class=%s sqlstate=%s module=%s function=%s line=%s",
                         type(error).__name__, safe_state, module, function, line,
                         exc_info=False, stack_info=False)
    # Flask's default exception logger includes raw messages and traceback paths.
    app.log_exception = sanitized_exception_log
    db.init_app(app)
    from .i18n import init_i18n
    init_i18n(app)
    from . import models  # Register all tables before migration discovery.

    migrate.init_app(app, db)
    login_manager.init_app(app)
    @app.before_request
    def bound_medical_upload():
        # Enforce before CSRF parses multipart data, not after it has been spooled.
        if request.endpoint == "documents.upload" and request.method == "POST":
            request.max_content_length = 10_100_000
            request.max_form_memory_size = 64_000
            request.max_form_parts = 12
    csrf.init_app(app)
    if local_maintenance:
        from .local_maintenance import bind_local_guard
        bind_local_guard(app)
    from .auth import auth, validate_session
    app.register_blueprint(auth)
    from .accounts import accounts
    app.register_blueprint(accounts)
    from .attendance import attendance, register_commands
    app.register_blueprint(attendance)
    from .leave import leave
    app.register_blueprint(leave)
    from .leave.finance_routes import balances
    app.register_blueprint(balances)
    from .documents import documents
    app.register_blueprint(documents)
    from .notifications import notifications, register_socket
    app.register_blueprint(notifications)
    register_socket(app)
    register_commands(app)
    from .initial_setup import initial_setup
    app.cli.add_command(initial_setup)
    from .app_db_upgrade import app_db_upgrade
    app.cli.add_command(app_db_upgrade)
    from .reset_user_password import reset_user_password
    app.cli.add_command(reset_user_password)
    from .production_maintenance import attendance_maintenance_prod
    app.cli.add_command(attendance_maintenance_prod)
    app.before_request(validate_session)
    login_manager.login_view = "auth.login"
    login_manager.login_message = _l('Please sign in to continue.')

    @app.errorhandler(CSRFError)
    def csrf_error(error):
        return render_template("error.html", message=_l('This page has expired. Reload it and try again.')), 400

    @app.errorhandler(SQLAlchemyError)
    def database_error(error):
        db.session.rollback()
        return render_template("error.html", message=_l('We could not complete your request. Please try again later.')), 503

    @app.errorhandler(403)
    def forbidden(error):
        return render_template("error.html", message=_l('You do not have access to this page.')), 403

    @app.errorhandler(413)
    def oversized_upload(error):
        return render_template("error.html", message=_l('The file or request is too large. The file limit is 10 MB.')), 413

    @app.errorhandler(HTTPException)
    def generic_http_error(error):
        messages = {
            400: _l('This request is invalid or has expired. Reload the page.'),
            403: _l('You do not have access to this page.'),
            404: _l('The page was not found.'),
            405: _l('This action is not available for this request.'),
            429: _l('Too many attempts. Try again later.'),
            500: _l('We could not complete your request. Please try again later.'),
        }
        if error.code not in messages:
            return error
        response = make_response(render_template("error.html", message=messages[error.code]), error.code)
        # Preserve protocol headers without copying the original HTML body or its length.
        original = error.get_response()
        for name in ("Allow", "Retry-After", "WWW-Authenticate"):
            for value in original.headers.getlist(name):
                response.headers.add(name, value)
        return response

    @app.get("/")
    def home():
        return render_template("home.html")

    @app.get("/health")
    def health():
        # Liveness only; no database access.
        return jsonify(status="ok")

    return app
