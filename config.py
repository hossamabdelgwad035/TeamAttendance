"""Environment configuration; never writes to .env."""
import os
import logging
import re
from pathlib import Path
from dotenv import load_dotenv
from sqlalchemy.engine import make_url


def production_mode(value):
    mode = value.strip().lower()
    if mode not in {"production", "development", "testing"}:
        logging.getLogger(__name__).warning("Unrecognized APP_ENV; production cookie security enabled.")
    return mode not in {"development", "testing"}


def trusted_proxy_hops(value):
    if (isinstance(value, int) and not isinstance(value, bool) and value >= 0):
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        try:
            return int(value)
        except ValueError:
            pass
    logging.getLogger(__name__).warning("Invalid TRUSTED_PROXY_HOPS; forwarded headers are not trusted.")
    return 0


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
            "pool_pre_ping": True, "hide_parameters": True, "echo": False,
            "connect_args": {"connect_timeout": 10}}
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
    production = production_mode(os.environ.get("APP_ENV", "production"))
    return {
        "SECRET_KEY": secret,
        "SQLALCHEMY_DATABASE_URI": uri,
        "SQLALCHEMY_ENGINE_OPTIONS": options,
        "SQLALCHEMY_TRACK_MODIFICATIONS": False,
        "DEBUG": False,
        "APP_ENV": os.environ.get("APP_ENV", "production").strip().lower(),
        "SESSION_COOKIE_HTTPONLY": True,
        "SESSION_COOKIE_SAMESITE": "Lax",
        "SESSION_COOKIE_SECURE": production,
        "REMEMBER_COOKIE_SECURE": production,
        "TRUSTED_PROXY_HOPS": os.environ.get("TRUSTED_PROXY_HOPS", "0"),
    }
