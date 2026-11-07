"""Local durable ownership receipts. No credentials, database access or SQL here."""
from copy import deepcopy
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid

FAILURE_CODES = frozenset({
    "RECEIPT_FAILURE", "RECEIPT_UNSAFE_PATH", "RECEIPT_CORRUPT", "RECEIPT_TARGET_MISMATCH",
    "RECEIPT_LOCKED", "RECEIPT_LOCK_MISSING", "RECEIPT_STATE_CHANGED", "RECEIPT_OPEN_FAILED",
    "RECEIPT_OWNERSHIP_CONFLICT", "RECEIPT_IMMUTABLE_ROW_CHANGED",
    "RECEIPT_MISSING", "RECEIPT_NOT_WRITABLE", "RECEIPT_SIZE_LIMIT", "RECEIPT_WRITE_UNCERTAIN",
    "RECEIPT_ALREADY_INITIALIZED", "RECEIPT_CATALOG_MISMATCH", "RECEIPT_AMBIGUOUS_TRANSACTION",
    "RECEIPT_DATABASE_MISMATCH", "RECEIPT_ACTIVE_RUN", "RECEIPT_RUN_ID_REJECTED", "RECEIPT_PROTECTED_ROW_CHANGED",
    "RECEIPT_UNREGISTERED_ROW", "RECEIPT_EMPTY_TRANSACTION", "RECEIPT_NO_PENDING_COMMIT",
    "RECEIPT_TRANSACTION_REJECTED", "RECEIPT_UNJOURNALED_COMMIT",
})


class ReceiptError(RuntimeError):
    def __init__(self, code):
        super().__init__("Durable validation receipt check failed; details suppressed.")
        self.code = code if isinstance(code, str) and code in FAILURE_CODES else "RECEIPT_FAILURE"


def require(condition, code):
    if condition is not True:
        raise ReceiptError(code)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    default=str).encode()).hexdigest()


def identifier(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except (ValueError, TypeError):
        return False


def safe_path(path):
    for part in (path, *path.parents):
        if part.exists() or part.is_symlink():
            info = part.lstat()
            require(not stat.S_ISLNK(info.st_mode) and not (
                getattr(info, "st_file_attributes", 0) & 0x400), "RECEIPT_UNSAFE_PATH")
    if path.exists() and path.is_file():
        require(path.stat().st_nlink == 1, "RECEIPT_UNSAFE_PATH")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "RECEIPT_CORRUPT")
        result[key] = value
    return result


class ReceiptStore:
    """An OS lock covers the entire read/reconcile/test/write lifecycle.

    An existing directory without its state is never silently reinitialized.
    Atomic replacement plus fsync protects ordinary crashes; this is not a
    distributed transaction or protection from a privileged filesystem attacker.
    """
    def __init__(self, root, target, tables):
        require(isinstance(target, dict) and set(target) == {"database", "role", "host", "port"}
                and target["host"] == "127.0.0.1" and type(target["port"]) is int and target["port"] == 5432
                and isinstance(target["database"], str) and isinstance(target["role"], str)
                and re.fullmatch(r"teamattendance_test_[0-9a-f]{16}", target["database"]) is not None
                and target["role"] == target["database"].replace("teamattendance_test_", "teamattendance_test_role_", 1),
                "RECEIPT_TARGET_MISMATCH")
        self.root = Path(root).absolute()
        self.target = dict(target)
        self.tables = sorted(tables)
        self.state = None
        self.new = False
        self.lock = None
        self.poisoned = False

    def __enter__(self):
        try:
            safe_path(self.root)
            self.root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                self.root.mkdir(mode=0o700)
                self.new = True
            except FileExistsError:
                require(self.root.is_dir(), "RECEIPT_UNSAFE_PATH")
            path = self.root / "lifecycle.lock"
            safe_path(path)
            require(self.new or path.is_file(), "RECEIPT_LOCK_MISSING")
            fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            self.lock = os.fdopen(fd, "r+b", buffering=0)
            if os.fstat(fd).st_size == 0:
                self.lock.write(b"0")
                os.fsync(fd)
            self.lock.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ReceiptError("RECEIPT_LOCKED") from None
            if not self.new:
                self._load()
            return self
        except (OSError, ValueError, ReceiptError) as error:
            if self.lock is not None:
                self.lock.close()
                self.lock = None
            if isinstance(error, ReceiptError):
                raise
            raise ReceiptError("RECEIPT_OPEN_FAILED") from None

    def __exit__(self, *args):
        if self.lock is not None:
            # Closing releases the kernel lock even after an interrupted run.
            self.lock.close()
            self.lock = None

    def _rows(self, value):
        require(isinstance(value, dict) and sorted(value) == self.tables, "RECEIPT_CORRUPT")
        for rows in value.values():
            require(isinstance(rows, dict), "RECEIPT_CORRUPT")
            for key, fingerprint in rows.items():
                require(identifier(key) and isinstance(fingerprint, str)
                        and re.fullmatch(r"[0-9a-f]{64}", fingerprint) is not None, "RECEIPT_CORRUPT")

    def _validate(self, state):
        require(isinstance(state, dict) and set(state) == {
            "version", "target", "catalog", "baseline", "runs"}, "RECEIPT_CORRUPT")
        require(type(state["version"]) is int and state["version"] == 1
                and state["target"] == self.target, "RECEIPT_TARGET_MISMATCH")
        require(isinstance(state["catalog"], str) and re.fullmatch(r"[0-9a-f]{64}", state["catalog"]) is not None,
                "RECEIPT_CORRUPT")
        self._rows(state["baseline"])
        require(isinstance(state["runs"], list), "RECEIPT_CORRUPT")
        seen = {t: set(state["baseline"][t]) for t in self.tables}
        ids = set()
        for index, run in enumerate(state["runs"]):
            require(isinstance(run, dict) and set(run) == {"id", "status", "owned", "transactions"}, "RECEIPT_CORRUPT")
            require(identifier(run["id"]) and run["id"] not in ids, "RECEIPT_CORRUPT")
            ids.add(run["id"])
            require(run["status"] in ("active", "passed", "failed", "interrupted")
                    and (run["status"] != "active" or index == len(state["runs"])-1), "RECEIPT_CORRUPT")
            self._rows(run["owned"])
            require(isinstance(run["transactions"], list), "RECEIPT_CORRUPT")
            previous = {t: {} for t in self.tables}
            tx_ids = set()
            for number, tx in enumerate(run["transactions"]):
                require(isinstance(tx, dict) and set(tx) == {"id", "status", "before", "after"}, "RECEIPT_CORRUPT")
                require(identifier(tx["id"]) and tx["id"] not in tx_ids, "RECEIPT_CORRUPT")
                tx_ids.add(tx["id"])
                self._rows(tx["before"])
                self._rows(tx["after"])
                require(tx["before"] == previous and tx["after"] != previous, "RECEIPT_CORRUPT")
                for table in self.tables:
                    require(set(previous[table]) <= set(tx["after"][table])
                            and not (set(tx["after"][table]) & seen[table]), "RECEIPT_OWNERSHIP_CONFLICT")
                    if table not in {"leave_requests", "leave_segments"}:
                        require(all(tx["after"][table][key] == value for key, value in previous[table].items()),
                                "RECEIPT_IMMUTABLE_ROW_CHANGED")
                require(tx["status"] in ("intent", "confirmed", "recovered_committed", "recovered_not_committed"),
                        "RECEIPT_CORRUPT")
                if tx["status"] == "intent":
                    require(number == len(run["transactions"])-1 and run["status"] == "active", "RECEIPT_CORRUPT")
                elif tx["status"] != "recovered_not_committed":
                    previous = tx["after"]
            require(run["owned"] == previous, "RECEIPT_CORRUPT")
            for table in self.tables:
                seen[table].update(run["owned"][table])

    def _load(self):
        path = self.root / "state.json"
        safe_path(path)
        require(path.is_file(), "RECEIPT_MISSING")
        try:
            with path.open("rb") as source:
                raw = source.read(16_000_001)
            require(len(raw) <= 16_000_000, "RECEIPT_CORRUPT")
            envelope = json.loads(raw, object_pairs_hook=unique_object)
            require(isinstance(envelope, dict) and set(envelope) == {"state", "sha256"}
                    and envelope["sha256"] == digest(envelope["state"]), "RECEIPT_CORRUPT")
            self._validate(envelope["state"])
            self.state = envelope["state"]
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            raise ReceiptError("RECEIPT_CORRUPT") from None

    def _save(self, state):
        require(self.lock is not None and not self.poisoned, "RECEIPT_NOT_WRITABLE")
        self._validate(state)
        # A lost/changed receipt while holding the lock must not be overwritten.
        # Locks coordinate this tool's writers; this also detects accidental or
        # uncoordinated changes before another database COMMIT can be authorized.
        try:
            if self.state is None:
                require(not (self.root/"state.json").exists(), "RECEIPT_STATE_CHANGED")
            else:
                previous = deepcopy(self.state)
                self._load()
                require(self.state == previous, "RECEIPT_STATE_CHANGED")
        except ReceiptError:
            self.poisoned = True
            raise
        raw = json.dumps({"state": state, "sha256": digest(state)}, sort_keys=True, separators=(",", ":")).encode()
        require(len(raw) <= 16_000_000, "RECEIPT_SIZE_LIMIT")
        temporary = self.root / ("pending-" + uuid.uuid4().hex + ".json")
        try:
            safe_path(self.root / "state.json")
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as output:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.root / "state.json")
            if os.name != "nt":
                fd = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            else:
                # Flush the replaced file; Python has no portable Windows directory fsync.
                with (self.root / "state.json").open("r+b") as output:
                    os.fsync(output.fileno())
        except OSError:
            self.poisoned = True
            raise ReceiptError("RECEIPT_WRITE_UNCERTAIN") from None
        self.state = deepcopy(state)

    def initialize(self, baseline, catalog):
        require(self.new and self.state is None, "RECEIPT_ALREADY_INITIALIZED")
        self._save({"version": 1, "target": self.target, "catalog": catalog,
                    "baseline": deepcopy(baseline), "runs": []})

    def expected(self, state=None, pending_after=False):
        state = self.state if state is None else state
        result = deepcopy(state["baseline"])
        for run in state["runs"]:
            rows = run["owned"]
            if pending_after and run["transactions"] and run["transactions"][-1]["status"] == "intent":
                rows = run["transactions"][-1]["after"]
            for table in self.tables:
                require(not (set(result[table]) & set(rows[table])), "RECEIPT_OWNERSHIP_CONFLICT")
                result[table].update(rows[table])
        return result

    def reconcile(self, actual, catalog):
        """Compare database reads only. Never repairs database rows or schema."""
        require(self.state is not None and catalog == self.state["catalog"], "RECEIPT_CATALOG_MISMATCH")
        state = deepcopy(self.state)
        pending = (state["runs"][-1] if state["runs"] and state["runs"][-1]["status"] == "active" else None)
        if pending and pending["transactions"] and pending["transactions"][-1]["status"] == "intent":
            tx = pending["transactions"][-1]
            before, after = self.expected(state), self.expected(state, pending_after=True)
            require(before != after, "RECEIPT_AMBIGUOUS_TRANSACTION")
            if actual == after:
                tx["status"], pending["owned"] = "recovered_committed", deepcopy(tx["after"])
            elif actual == before:
                tx["status"] = "recovered_not_committed"
            else:
                raise ReceiptError("RECEIPT_DATABASE_MISMATCH")
        else:
            require(actual == self.expected(state), "RECEIPT_DATABASE_MISMATCH")
        if pending:
            pending["status"] = "interrupted"
            self._save(state)

    def start(self, run_id=None):
        require(self.state is not None and not any(r["status"] == "active" for r in self.state["runs"]),
                "RECEIPT_ACTIVE_RUN")
        state = deepcopy(self.state)
        run_id = run_id or str(uuid.uuid4())
        require(identifier(run_id) and run_id not in {r["id"] for r in state["runs"]}, "RECEIPT_RUN_ID_REJECTED")
        state["runs"].append({"id": run_id, "status": "active", "owned": {t: {} for t in self.tables}, "transactions": []})
        self._save(state)
        return run_id

    def prepare(self, run_id, actual, inserted):
        state = deepcopy(self.state)
        run = state["runs"][-1]
        require(run["id"] == run_id and run["status"] == "active"
                and not any(tx["status"] == "intent" for tx in run["transactions"]), "RECEIPT_ACTIVE_RUN")
        protected = deepcopy(state["baseline"])
        for old in state["runs"][:-1]:
            for table in self.tables:
                protected[table].update(old["owned"][table])
        require(set(actual) == set(protected), "RECEIPT_DATABASE_MISMATCH")
        owned = {}
        for table in self.tables:
            require(all(actual[table].get(k) == v for k, v in protected[table].items()), "RECEIPT_PROTECTED_ROW_CHANGED")
            owned[table] = {k: v for k, v in actual[table].items() if k not in protected[table]}
            require(set(owned[table]) <= inserted.get(table, set()), "RECEIPT_UNREGISTERED_ROW")
        require(owned != run["owned"], "RECEIPT_EMPTY_TRANSACTION")
        run["transactions"].append({"id": str(uuid.uuid4()), "status": "intent",
                                    "before": deepcopy(run["owned"]), "after": owned})
        self._save(state)

    def confirm(self, run_id):
        state = deepcopy(self.state)
        run = state["runs"][-1]
        require(run["id"] == run_id and run["status"] == "active" and run["transactions"]
                and run["transactions"][-1]["status"] == "intent", "RECEIPT_NO_PENDING_COMMIT")
        tx = run["transactions"][-1]
        tx["status"], run["owned"] = "confirmed", deepcopy(tx["after"])
        self._save(state)

    def finish(self, run_id, actual, catalog, passed):
        self.reconcile(actual, catalog)
        state = deepcopy(self.state)
        run = state["runs"][-1]
        require(run["id"] == run_id and run["status"] == "interrupted", "RECEIPT_ACTIVE_RUN")
        run["status"] = "passed" if passed else "failed"
        self._save(state)


class SessionLifecycle:
    """Journal the real ORM root transaction; reject unjournaled engine commits."""
    def __init__(self, store, run_id, engine, guard, fingerprint):
        self.store, self.run_id, self.engine = store, run_id, engine
        self.guard, self.fingerprint = guard, fingerprint
        self.session = None
        self.connection = None
        self.commit_ready = False
        self.failed = False

    def assert_active(self, run_id):
        require(not self.failed and not self.store.poisoned and run_id == self.run_id
                and self.store.state["runs"][-1]["id"] == run_id
                and self.store.state["runs"][-1]["status"] == "active", "RECEIPT_ACTIVE_RUN")

    def before_commit(self, session):
        if session.get_bind() is not self.engine:
            return
        self.assert_active(self.run_id)
        require(not session.in_nested_transaction() and not self.commit_ready, "RECEIPT_TRANSACTION_REJECTED")
        try:
            session.flush()
            connection = session.connection()
            self.store.prepare(self.run_id, self.fingerprint(connection), self.guard.inserted)
            self.session, self.commit_ready = session, True
            self.connection = connection
        except Exception:
            self.failed = True
            raise

    def engine_commit(self, connection):
        require(connection.engine is self.engine and connection is self.connection
                and self.session is not None and self.commit_ready and not self.failed,
                "RECEIPT_UNJOURNALED_COMMIT")
        self.commit_ready = False

    def engine_rollback(self, connection):
        if connection is self.connection:
            # Leave the durable intent unresolved until a read-only reconciliation.
            self.commit_ready = False
            self.session = self.connection = None
            self.failed = True

    def after_commit(self, session):
        if session.get_bind() is not self.engine:
            return
        require(session is self.session and not self.commit_ready, "RECEIPT_TRANSACTION_REJECTED")
        try:
            self.store.confirm(self.run_id)
        except Exception:
            self.failed = True
            raise
        finally:
            self.session = self.connection = None

    @contextmanager
    def installed(self):
        from sqlalchemy import event
        from sqlalchemy.engine import Engine
        from sqlalchemy.orm import Session
        hooks = [(Session, "before_commit", self.before_commit),
                 (Session, "after_commit", self.after_commit), (Engine, "commit", self.engine_commit),
                 (Engine, "rollback", self.engine_rollback)]
        for target, name, handler in hooks:
            event.listen(target, name, handler)
        try:
            yield self
        finally:
            for target, name, handler in reversed(hooks):
                event.remove(target, name, handler)
