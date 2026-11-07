"""Private local storage, never under static; keys are server-generated UUIDs."""
import os
from pathlib import Path
import re
import stat
import uuid
from flask import current_app


class StorageError(RuntimeError):
    pass


def root():
    # instance/ is ignored by Git. Deployment must mount this as durable private storage.
    configured = current_app.config.get("PRIVATE_DOCUMENT_ROOT")
    if not configured and not current_app.testing:
        configured = os.environ.get("TEAMATTENDANCE_PRIVATE_DOCUMENT_ROOT")
    path = Path(configured or Path(current_app.instance_path)/"medical").absolute()
    static = Path(current_app.static_folder).resolve()
    project = Path(current_app.root_path).parent.resolve()
    instance = Path(current_app.instance_path).resolve()
    if (path == project or project in path.parents) and path != instance and instance not in path.parents:
        raise StorageError()
    if path.is_symlink() or (path.exists() and path.resolve() != path) or path == static or static in path.parents:
        raise StorageError()
    path.mkdir(mode=0o700,parents=True,exist_ok=True)
    if path.resolve() != path: raise StorageError()
    return path


def location(key):
    if not isinstance(key,str) or not re.fullmatch(r"[0-9a-f]{32}",key): raise StorageError()
    path = root()/key
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise StorageError()
    return path


def put(data, key=None):
    key = key or uuid.uuid4().hex
    path = location(key)
    try:
        descriptor = os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(descriptor,"wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
    except OSError:
        raise StorageError() from None
    return key


def read(key):
    try:
        path = location(key)
        with path.open("rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode): raise StorageError()
            data = source.read(10_000_001)
        if not data or len(data) > 10_000_000: raise StorageError()
        return data
    except OSError:
        raise StorageError() from None


def delete(key):
    try:
        location(key).unlink(missing_ok=True)
    except OSError:
        raise StorageError() from None
