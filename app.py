"""Compatibility launcher; Flask CLI uses app:create_app."""
from app import create_app

app = create_app()

if __name__ == "__main__":
    app.run()
