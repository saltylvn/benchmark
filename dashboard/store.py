"""Small durable state for the dashboard: approvals, teamwork on items, and the Slack log.

One JSON document. By default it is a file, written atomically under a lock, so a
restart keeps who approved what. With ``DATABASE_URL`` set it lives in one Postgres
row instead, for hosts like Render's free plan that wipe the disk on every restart.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from .insights import HERE

DEFAULT_STATE_DIR = HERE / "var"
T = TypeVar("T")
log = logging.getLogger(__name__)


class StoreError(RuntimeError):
    """Saved state could not be read or written."""


class JsonStore:
    def __init__(self, path: Path | str | None):
        self.path = Path(path) if path else None
        self._lock = threading.RLock()
        self._data: dict[str, Any] = self._read()
        self._blobs: dict[str, Any] = {}

    def _read(self) -> dict[str, Any]:
        if not self.path or not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except OSError as error:
            raise StoreError(f"Can't read the state file: {type(error).__name__}") from error
        except ValueError:
            pass  # not JSON, or not text
        # A damaged file should not take the dashboard down; start clean and keep every bad copy.
        aside = self.path.with_suffix(f".corrupt-{time.time_ns()}.json")
        self.path.rename(aside)
        log.error("The state file was damaged, so approvals and notes start empty. The old file is kept as %s", aside.name)
        return {}

    def _write(self, data: dict[str, Any]) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)

    def read(self) -> dict[str, Any]:
        """A private copy of everything, so a page renders from one consistent moment."""
        with self._lock:
            return copy.deepcopy(self._data)

    def transact(self, change: Callable[[dict[str, Any]], T]) -> T:
        """Run ``change`` on the data under the lock and save it. If it raises, nothing changes."""
        with self._lock:
            draft = copy.deepcopy(self._data)
            result = change(draft)
            self._write(draft)
            self._data = draft
            return result

    # -- imported job data. Saved apart from the main document, which every page reads, and named by
    #    its own contents, so a saved copy never changes and can be kept in memory.

    def put_blob(self, value: Any) -> str:
        text = json.dumps(value, sort_keys=True, ensure_ascii=False)
        name = hashlib.sha256(text.encode()).hexdigest()
        with self._lock:
            self._save_blob(name, text)
            self._blobs[name] = json.loads(text)
        return name

    def blob(self, name: str) -> Any:
        with self._lock:
            if name not in self._blobs:
                self._blobs[name] = json.loads(self._load_blob(name))
            return copy.deepcopy(self._blobs[name])

    def keep_blobs(self, names: set[str]) -> None:
        """Delete every saved copy except ``names``."""
        with self._lock:
            self._drop_blobs(names)
            self._blobs = {k: v for k, v in self._blobs.items() if k in names}

    def _blob_dir(self) -> Path | None:
        return self.path.parent / "imports" if self.path else None

    def _save_blob(self, name: str, text: str) -> None:
        folder = self._blob_dir()
        if folder:
            folder.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(tmp, folder / f"{name}.json")

    def _load_blob(self, name: str) -> str:
        folder = self._blob_dir()
        try:
            if folder:
                return (folder / f"{name}.json").read_text(encoding="utf-8")
        except OSError as error:
            raise StoreError("The imported jobs file is missing") from error
        raise StoreError("The imported jobs are missing")

    def _drop_blobs(self, keep: set[str]) -> None:
        folder = self._blob_dir()
        if folder and folder.is_dir():
            for file in folder.glob("*.json"):
                if file.stem not in keep:
                    file.unlink(missing_ok=True)

    def get(self, key: str, default: Any = None) -> Any:
        return self.read().get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.put_in([key], value)

    def update(self, key: str, inner: str, value: Any) -> None:
        self.put_in([key, inner], value)

    def put_in(self, path: list[str], value: Any) -> None:
        """Set data[path[0]][path[1]]...[path[-1]] = value in one locked write."""

        def change(data: dict[str, Any]) -> None:
            node = data
            for part in path[:-1]:
                node = node.setdefault(part, {})
            node[path[-1]] = value

        self.transact(change)

    def append(self, key: str, value: Any, keep: int = 200) -> None:
        def change(data: dict[str, Any]) -> None:
            items = data.setdefault(key, [])
            items.append(value)
            del items[:-keep]

        self.transact(change)


class PostgresStore(JsonStore):
    """The same document in one Postgres row, for hosts whose disk is wiped on restart.

    Every change locks the row, so two people (or two workers) can never overwrite each other.
    """

    def __init__(self, url: str):
        import psycopg  # only needed when DATABASE_URL is set

        self._pg = psycopg
        self._url = url
        self._conn: Any = None
        self._lock = threading.RLock()
        self._blobs = {}
        with self._lock, self._row(lock=False):
            pass  # connect now, so a wrong DATABASE_URL stops the deploy instead of losing work later

    def _connect(self) -> None:
        self._conn = self._pg.connect(self._url, connect_timeout=10, prepare_threshold=None)  # safe behind a connection pooler
        with self._conn.transaction():
            self._conn.execute("CREATE TABLE IF NOT EXISTS benchmark_state (id int PRIMARY KEY CHECK (id = 1), data jsonb NOT NULL)")
            self._conn.execute("INSERT INTO benchmark_state VALUES (1, '{}') ON CONFLICT (id) DO NOTHING")
            self._conn.execute("CREATE TABLE IF NOT EXISTS benchmark_imports (name text PRIMARY KEY, data jsonb NOT NULL)")

    def _fetch(self, sql: str) -> dict[str, Any]:
        # Fail within seconds instead of holding every request behind one stuck lock.
        self._conn.execute("SET LOCAL lock_timeout = '5s'")
        self._conn.execute("SET LOCAL statement_timeout = '10s'")
        return self._conn.execute(sql).fetchone()[0]

    @contextmanager
    def _row(self, lock: bool) -> Iterator[dict[str, Any]]:
        sql = "SELECT data FROM benchmark_state WHERE id = 1" + (" FOR UPDATE" if lock else "")
        try:
            try:
                if self._conn is None or self._conn.closed:
                    self._connect()
                data = self._fetch(sql)
            except (self._pg.errors.LockNotAvailable, self._pg.errors.QueryCanceled):
                raise
            except self._pg.OperationalError:
                # Free databases drop idle connections. Nothing has been written yet, so one fresh try is safe.
                if self._conn is not None:
                    self._conn.close()
                self._connect()
                data = self._fetch(sql)
            yield data
            self._conn.commit()
        except BaseException as error:
            if self._conn is not None and not self._conn.closed:
                self._conn.rollback()
            if isinstance(error, self._pg.Error):
                raise StoreError(type(error).__name__) from error  # the message can hold connection details
            raise

    def read(self) -> dict[str, Any]:
        with self._lock, self._row(lock=False) as data:
            return data

    def transact(self, change: Callable[[dict[str, Any]], T]) -> T:
        with self._lock, self._row(lock=True) as data:
            result = change(data)
            self._conn.execute("UPDATE benchmark_state SET data = %s::jsonb WHERE id = 1", (json.dumps(data, ensure_ascii=False),))
            return result

    def _save_blob(self, name: str, text: str) -> None:
        with self._row(lock=False):
            self._conn.execute("INSERT INTO benchmark_imports VALUES (%s, %s::jsonb) ON CONFLICT (name) DO NOTHING", (name, text))

    def _load_blob(self, name: str) -> str:
        with self._row(lock=False):
            found = self._conn.execute("SELECT data::text FROM benchmark_imports WHERE name = %s", (name,)).fetchone()
        if found is None:
            raise StoreError("The imported jobs are missing")
        return found[0]

    def _drop_blobs(self, keep: set[str]) -> None:
        with self._row(lock=False):
            self._conn.execute("DELETE FROM benchmark_imports WHERE NOT (name = ANY(%s))", (list(keep),))


def open_store(env: dict[str, str], state_dir: Path | str | None) -> JsonStore:
    """DATABASE_URL wins; else a file in the state dir; else memory only."""
    url = env.get("DATABASE_URL", "").strip()
    if url:
        return PostgresStore(url)
    return JsonStore(Path(state_dir) / "state.json" if state_dir else None)
