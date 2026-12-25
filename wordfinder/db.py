"""SQLite-Zugriff. Eine Verbindung, durch ein Lock serialisiert; Transaktionen bleiben kurz."""

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# Jede Migration läuft genau einmal; user_version merkt sich den Stand. Nur anhängen, nie ändern.
MIGRATIONS = [
    """
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

    -- Ein Suchlauf: Begriffe, Rhythmus und Benachrichtigung.
    CREATE TABLE watches (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        terms TEXT NOT NULL,
        exclude TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        interval_min INTEGER NOT NULL,
        spike_enabled INTEGER NOT NULL,
        spike_min INTEGER NOT NULL,
        notify TEXT NOT NULL,
        recipients TEXT NOT NULL,
        digest_hour INTEGER NOT NULL,
        last_mail INTEGER NOT NULL,
        changed_at INTEGER NOT NULL
    );

    CREATE TABLE sources (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,
        url TEXT NOT NULL DEFAULT '',
        selector TEXT NOT NULL DEFAULT '',
        ignore TEXT NOT NULL DEFAULT '',
        language TEXT NOT NULL DEFAULT '',
        enabled INTEGER NOT NULL DEFAULT 1,
        revision INTEGER NOT NULL DEFAULT 0,
        etag TEXT,
        last_modified TEXT,
        snapshot TEXT,
        last_ok INTEGER,
        last_error TEXT,
        fail_count INTEGER NOT NULL DEFAULT 0,
        not_before INTEGER NOT NULL DEFAULT 0
    );

    -- Welche Quellen nutzt ein Suchlauf? baseline = 0: Der nächste Abruf liefert den
    -- Altbestand; der zählt nicht als Häufung und löst keine E-Mail aus.
    CREATE TABLE links (
        watch_id INTEGER NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
        source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
        last_run INTEGER,
        baseline INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (watch_id, source_id)
    ) WITHOUT ROWID;

    CREATE TABLE items (
        id INTEGER PRIMARY KEY,
        source_name TEXT NOT NULL,
        item_key TEXT NOT NULL UNIQUE,
        url TEXT NOT NULL,
        title TEXT NOT NULL,
        title_key TEXT NOT NULL,
        summary TEXT NOT NULL,
        published_at INTEGER,
        found_at INTEGER NOT NULL,
        last_seen INTEGER NOT NULL
    );
    CREATE INDEX items_last_seen ON items(last_seen);

    CREATE TABLE item_sources (
        source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
        item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        PRIMARY KEY (source_id, item_id)
    ) WITHOUT ROWID;
    CREATE INDEX item_sources_item ON item_sources(item_id);

    CREATE TABLE hits (
        id INTEGER PRIMARY KEY,
        item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        watch_id INTEGER NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
        title_key TEXT NOT NULL,
        snippet TEXT NOT NULL,
        found_at INTEGER NOT NULL,
        event_at INTEGER NOT NULL,
        initial INTEGER NOT NULL,
        duplicates INTEGER NOT NULL DEFAULT 0,
        seen INTEGER NOT NULL DEFAULT 0,
        mailed INTEGER NOT NULL DEFAULT 0,
        UNIQUE (item_id, watch_id)
    );
    CREATE INDEX hits_event ON hits(watch_id, event_at);
    CREATE INDEX hits_title ON hits(watch_id, title_key);
    CREATE INDEX hits_unmailed ON hits(watch_id) WHERE mailed = 0;

    CREATE TABLE anomalies (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        watch_id INTEGER NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
        source_id INTEGER REFERENCES sources(id) ON DELETE CASCADE,
        title TEXT NOT NULL,
        detail TEXT NOT NULL,
        url TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        seen INTEGER NOT NULL DEFAULT 0,
        mailed INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX anomalies_watch ON anomalies(watch_id, created_at);
    """,
]


class Database:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        for pragma in ("journal_mode=WAL", "synchronous=NORMAL", "foreign_keys=ON"):
            self._conn.execute(f"PRAGMA {pragma}")
        self._migrate()

    def _migrate(self) -> None:
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS):
            raise RuntimeError("Die Datenbank stammt von einer neueren Wordfinder-Version.")
        for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
            try:
                self._conn.executescript(f"BEGIN; {script}; PRAGMA user_version={number}; COMMIT;")
            except sqlite3.Error:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def all(self, sql: str, *args: object) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def one(self, sql: str, *args: object) -> sqlite3.Row | None:
        with self._lock:
            row: sqlite3.Row | None = self._conn.execute(sql, args).fetchone()
            return row

    def close(self) -> None:
        with self._lock:
            self._conn.close()
