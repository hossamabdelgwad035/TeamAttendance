"""Environment configuration; never writes to .env."""
import os
from pathlib import Path
from dotenv import load_dotenv
from sqlalchemy.engine import make_url


def database_settings(database_url):
    try:
        url = make_url(database_url)
        if url.drivername in {"postgres", "postgresql"}:
            url = url.set(drivername="postgresql+psycopg2")
        if url.drivername != "postgresql+psycopg2":
            raise ValueError
        mode = url.query.get("sslmode", "require")
        if mode not in {"require", "verify-ca", "verify-full"}:
            raise ValueError
        return url.update_query_dict({"sslmode": mode}), {
            "pool_pre_ping": True, "connect_args": {"connect_timeout": 10}}
    except Exception:
        raise RuntimeError("DATABASE_URL must be a valid PostgreSQL URL using secure SSL.") from None


def environment_config():
    load_dotenv(Path(__file__).with_name(".env"), override=False)
    secret = os.environ.get("SECRET_KEY")
    database_url = os.environ.get("DATABASE_URL")
    if not secret or not secret.strip():
        raise RuntimeError("SECRET_KEY is required.")
    if not database_url or not database_url.strip():
        raise RuntimeError("DATABASE_URL is required.")
    uri, options = database_settings(database_url)
    production = os.environ.get("APP_ENV", "production").lower() == "production"
    return {
        "SECRET_KEY": secret,
        "SQLALCHEMY_DATABASE_URI": uri,
        "SQLALCHEMY_ENGINE_OPTIONS": options,
        "SQLALCHEMY_TRACK_MODIFICATIONS": False,
        "DEBUG": False,
        "SESSION_COOKIE_HTTPONLY": True,
        "SESSION_COOKIE_SAMESITE": "Lax",
        "SESSION_COOKIE_SECURE": production,
        "REMEMBER_COOKIE_SECURE": production,
    }
