import asyncio
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_network
from zoneinfo import ZoneInfo

import pytest

from wordfinder.config import Settings
from wordfinder.db import Database
from wordfinder.engine import Store

PASSWORD = "ein-langes-testpasswort"
NOW = 1_790_000_000


@pytest.fixture
def settings(tmp_path):
    return Settings(
        admin_password=PASSWORD,
        data_dir=tmp_path,
        timezone=ZoneInfo("Europe/Berlin"),
        allowed_private_nets=(ip_network("127.0.0.0/8"),),
        host_delay=0,
    )


@pytest.fixture
def db(settings):
    database = Database(settings.db_path)
    yield database
    database.close()


@pytest.fixture
def store(db, settings):
    return Store(db, settings)


class Site:
    """Kleiner echter Webserver; routes: Pfad -> (Status, Header, Inhalt) oder Funktion."""

    def __init__(self):
        self.routes: dict[str, tuple | Callable] = {}
        self.requests: list[tuple[str, dict]] = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                site.requests.append((self.path, dict(self.headers)))
                route = site.routes.get(self.path.split("?")[0], (404, {}, b""))
                status, headers, body = route(self) if callable(route) else route
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def site(monkeypatch):
    s = Site()
    monkeypatch.setattr("wordfinder.net.ALLOWED_PORTS", {80, 443, s.server.server_port})
    yield s
    s.server.shutdown()
    s.server.server_close()


@pytest.fixture
def make(db):
    """Legt Suchlauf und Quelle an und verknüpft sie."""

    class Make:
        def source(self, kind="feed", url="https://example.org/feed", **kw):
            data = {"name": "Quelle", "kind": kind, "url": url} | kw
            return self._insert("sources", data)

        def watch(self, terms="Geotextil*", sources=(), **kw):
            data = {
                "name": "Suche",
                "terms": terms,
                "exclude": "",
                "interval_min": 60,
                "spike_enabled": 1,
                "spike_min": 5,
                "notify": "none",
                "recipients": "",
                "digest_hour": 7,
                "last_mail": NOW,
                "changed_at": NOW,
            } | kw
            baseline = data.pop("baseline", 0)
            wid = self._insert("watches", data)
            with db.tx() as c:
                for s in sources:
                    c.execute(
                        "INSERT INTO links(watch_id,source_id,baseline) VALUES(?,?,?)",
                        (wid, s, baseline),
                    )
            return wid

        def _insert(self, table, data):
            with db.tx() as c:
                return c.execute(
                    f"INSERT INTO {table}({','.join(data)}) VALUES({','.join('?' * len(data))})",
                    tuple(data.values()),
                ).lastrowid

        def row(self, table, row_id):
            return db.one(f"SELECT * FROM {table} WHERE id=?", row_id)

    return Make()


@pytest.fixture
def run():
    return asyncio.run
