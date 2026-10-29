"""TeamAttendance application factory."""
from flask import Flask, jsonify, render_template
from config import environment_config
from .extensions import csrf, db, login_manager, migrate


def create_app(test_config=None):
    app = Flask(__name__)
    if test_config is None:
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
    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    csrf.init_app(app)

    @app.get("/")
    def home():
        return render_template("home.html")

    @app.get("/health")
    def health():
        # Liveness only; no database access.
        return jsonify(status="ok")

    return app
