"""Manual read-only check. Importing this module never connects."""
import os
from pathlib import Path
import psycopg2
from dotenv import load_dotenv
from config import database_settings


def main():
    load_dotenv(Path(__file__).with_name(".env"), override=False)
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print("Database check failed: DATABASE_URL is required.")
        return 1
    connection = None
    try:
        url, _ = database_settings(database_url)
        connection = psycopg2.connect(
            url.set(drivername="postgresql").render_as_string(hide_password=False),
            connect_timeout=10,
            options="-c default_transaction_read_only=on -c statement_timeout=10000",
        )
        connection.set_session(readonly=True)
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            if cursor.fetchone() != (1,):
                raise RuntimeError
        if not connection.info.ssl_in_use:
            raise RuntimeError
        print("Database connection successful; read-only query passed; client SSL active.")
        return 0
    except Exception:
        print("Database check failed. Check connectivity and secure configuration; details suppressed.")
        return 1
    finally:
        if connection is not None:
            connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
