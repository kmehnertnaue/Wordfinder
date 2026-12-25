"""Zeitplan, Abruf, Trefferbildung und Erkennung von Auffälligkeiten."""

import asyncio
import functools
import hashlib
import logging
import math
import sqlite3
import time
from collections.abc import Iterable, Sequence
from typing import Any

from . import extract, mail
from .config import Settings
from .db import Database
from .extract import Entry
from .matching import normalize, parse, snippet
from .net import ConnectionFailed, Fetcher, FetchError, Response

log = logging.getLogger(__name__)

DAY = 86400
TICK = 5
GDELT_DELAY = 10.0  # GDELT erlaubt eine Anfrage je 5 Sekunden, drosselt aber oft schon früher.
# So viele Fehlversuche in Folge gelten als Ausfall. Mit den wachsenden Pausen sind das gut eine
# Stunde, bei GDELT rund zehn Stunden: Der Dienst weist Anfragen regelmäßig vorübergehend ab.
FAILS_BEFORE_ALERT = 5
GDELT_FAILS_BEFORE_ALERT = 8
MAX_BACKOFF = 12 * 3600


def is_search(source: sqlite3.Row | dict[str, Any]) -> bool:
    """Quellen, die je Suchlauf mit dessen Begriffen abgefragt werden."""
    return source["kind"] == "gdelt" or "{query}" in source["url"]


class Store:
    """Alle schreibenden Abläufe auf der Datenbank; ohne Netzwerk und damit gut testbar."""

    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings

    # --- Treffer ---------------------------------------------------------------------------

    def _add_hit(
        self,
        c: sqlite3.Connection,
        watch_id: int,
        item: sqlite3.Row,
        text: str,
        now: int,
        initial: bool,
        new_item: bool,
    ) -> None:
        published = item["published_at"]
        event = published if published and now - 30 * DAY < published <= now else now
        if len(item["title_key"]) >= 25:
            twin = c.execute(
                "SELECT id FROM hits WHERE watch_id=? AND title_key=? AND item_id<>? "
                "AND abs(event_at-?) < ?",
                (watch_id, item["title_key"], item["id"], event, 3 * DAY),
            ).fetchone()
            if twin:
                if new_item:
                    c.execute("UPDATE hits SET duplicates=duplicates+1 WHERE id=?", (twin["id"],))
                return
        c.execute(
            "INSERT OR IGNORE INTO hits"
            "(item_id,watch_id,title_key,snippet,found_at,event_at,initial,mailed)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (item["id"], watch_id, item["title_key"], text, now, event, initial, initial),
        )

    def _match(
        self,
        c: sqlite3.Connection,
        watch: sqlite3.Row,
        items: Iterable[tuple[sqlite3.Row, bool]],
        now: int,
        initial: bool,
        trusted: bool = False,
    ) -> None:
        """trusted: Der Suchdienst hat im Volltext gefunden; hier greifen nur noch Ausschlüsse."""
        terms, exclude = parse(watch["terms"]), parse(watch["exclude"])
        for item, new_item in items:
            text = f"{item['title']}\n{item['summary']}"
            found = terms.search(text)
            if (found or trusted) and not exclude.search(text):
                body = item["summary"]
                self._add_hit(
                    c,
                    watch["id"],
                    item,
                    snippet(body, terms.search(body)),
                    now,
                    initial,
                    new_item,
                )

    def ingest(
        self, source: sqlite3.Row, entries: Sequence[Entry], now: int, watch: sqlite3.Row | None
    ) -> None:
        """Speichert Einträge und bildet Treffer. watch ist nur bei Suchquellen gesetzt."""
        with self.db.tx() as c:
            if not self._current(c, source):
                return
            links = c.execute(
                "SELECT w.*, l.baseline FROM links l JOIN watches w ON w.id=l.watch_id "
                "WHERE l.source_id=? AND w.enabled",
                (source["id"],),
            ).fetchall()
            if watch is not None:
                links = [
                    r
                    for r in links
                    if r["id"] == watch["id"] and r["changed_at"] == watch["changed_at"]
                ]
            stale = now - self.settings.retention_days * DAY
            fresh: list[tuple[sqlite3.Row, bool]] = []
            for e in entries:
                if e.published and e.published < stale:
                    continue
                title = normalize(e.title)[:500]
                key = "" if source["kind"] == "page" else extract.title_key(title)
                new_item = c.execute(
                    "INSERT OR IGNORE INTO items(source_name,item_key,url,title,title_key,summary,"
                    "published_at,found_at,last_seen) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        source["name"],
                        e.key,
                        e.url,
                        title,
                        key,
                        normalize(e.summary),
                        e.published,
                        now,
                        now,
                    ),
                ).rowcount
                item = c.execute("SELECT * FROM items WHERE item_key=?", (e.key,)).fetchone()
                c.execute("UPDATE items SET last_seen=? WHERE id=?", (now, item["id"]))
                new_here = c.execute(
                    "INSERT OR IGNORE INTO item_sources(source_id,item_id) VALUES(?,?)",
                    (source["id"], item["id"]),
                ).rowcount
                if new_here or watch is not None:
                    fresh.append((item, bool(new_item)))
            for w in links:
                self._match(c, w, fresh, now, not w["baseline"], trusted=watch is not None)

    def rematch(self, watch_id: int, now: int) -> None:
        """Wendet geänderte Begriffe oder Quellen auf den gespeicherten Bestand an."""
        with self.db.tx() as c:
            watch = c.execute("SELECT * FROM watches WHERE id=?", (watch_id,)).fetchone()
            exclude = parse(watch["exclude"])
            if exclude.lines:
                rows = c.execute(
                    "SELECT h.id, i.title, i.summary FROM hits h JOIN items i ON i.id=h.item_id "
                    "WHERE h.watch_id=?",
                    (watch_id,),
                ).fetchall()
                drop = [(r["id"],) for r in rows if exclude.search(f"{r['title']}\n{r['summary']}")]
                c.executemany("DELETE FROM hits WHERE id=?", drop)
            for source in c.execute(
                "SELECT s.* FROM sources s JOIN links l ON l.source_id=s.id "
                "WHERE l.watch_id=? AND s.last_ok IS NOT NULL",
                (watch_id,),
            ).fetchall():
                if is_search(source):
                    continue
                items = c.execute(
                    "SELECT i.* FROM items i JOIN item_sources x ON x.item_id=i.id "
                    "WHERE x.source_id=?",
                    (source["id"],),
                )
                self._match(c, watch, ((i, False) for i in items), now, True)
                c.execute(
                    "UPDATE links SET baseline=1 WHERE watch_id=? AND source_id=?",
                    (watch_id, source["id"]),
                )

    # --- Webseiten -------------------------------------------------------------------------

    def page(self, source: sqlite3.Row, lines: list[str], now: int) -> None:
        text = "\n".join(lines)
        old = source["snapshot"]
        removed: list[str] = []
        if old is None:
            added = lines
        else:
            added, removed = extract.page_diff(old.split("\n"), lines)
        if added:
            body = "\n".join(added)
            digest = hashlib.sha256(f"{now}|{body}".encode()).hexdigest()[:16]
            title = source["name"] if old is None else f"Neuer Text auf: {source['name']}"
            entry = Entry(
                f"page:{source['id']}:{digest}", source["url"], title, body[: extract.MAX_PAGE]
            )
            self.ingest(source, [entry], now, None)
        with self.db.tx() as c:
            if not self._current(c, source):
                return
            c.execute("UPDATE sources SET snapshot=? WHERE id=?", (text, source["id"]))
            if old is not None and (added or removed):
                detail = "\n".join([f"+ {x}" for x in added] + [f"− {x}" for x in removed])
                self._alert_all(c, source, "change", f"Seite geändert: {source['name']}", detail, 1)

    # --- Status und Auffälligkeiten --------------------------------------------------------

    def _current(self, c: sqlite3.Connection, source: sqlite3.Row) -> bool:
        """Falsch, wenn die Quelle während des Abrufs geändert oder gelöscht wurde."""
        row = c.execute("SELECT revision FROM sources WHERE id=?", (source["id"],)).fetchone()
        return row is not None and row["revision"] == source["revision"]

    def _alert_all(
        self,
        c: sqlite3.Connection,
        source: sqlite3.Row,
        kind: str,
        title: str,
        detail: str,
        baseline: int,
    ) -> None:
        if len(detail) > 4000:
            detail = detail[:4000] + "\n… (gekürzt)"
        c.execute(
            "INSERT INTO anomalies(kind,watch_id,source_id,title,detail,url,created_at) "
            "SELECT ?,l.watch_id,l.source_id,?,?,?,? FROM links l JOIN watches w ON w.id=l.watch_id"
            " WHERE l.source_id=? AND w.enabled AND l.baseline>=?",
            (kind, title, detail, source["url"], int(time.time()), source["id"], baseline),
        )

    def finish(
        self,
        source: sqlite3.Row,
        watch_ids: list[int],
        now: int,
        error: FetchError | None,
        validators: tuple[str | None, str | None] | None = None,
    ) -> None:
        with self.db.tx() as c:
            if not self._current(c, source):
                return
            sid = source["id"]
            if error is None:
                c.execute(
                    "UPDATE sources SET last_ok=?,last_error=NULL,fail_count=0,not_before=0 "
                    "WHERE id=?",
                    (now, sid),
                )
                if validators:
                    c.execute(
                        "UPDATE sources SET etag=?,last_modified=? WHERE id=?", (*validators, sid)
                    )
                c.executemany(
                    "UPDATE links SET last_run=?,baseline=1 WHERE source_id=? AND watch_id=?",
                    [(now, sid, w) for w in watch_ids],
                )
                return
            fails = source["fail_count"] + 1
            pause = max(min(300 * 2 ** min(fails - 1, 10), MAX_BACKOFF), error.retry_after or 0)
            c.execute(
                "UPDATE sources SET last_error=?,fail_count=?,not_before=? WHERE id=?",
                (str(error), fails, now + pause, sid),
            )
            gdelt = source["kind"] == "gdelt"
            if fails == (GDELT_FAILS_BEFORE_ALERT if gdelt else FAILS_BEFORE_ALERT):
                title = f"Quelle nicht erreichbar: {source['name']}"
                self._alert_all(c, source, "failure", title, str(error), 0)

    def detect_spikes(self, now: int) -> None:
        with self.db.tx() as c:
            for w in c.execute("SELECT * FROM watches WHERE enabled AND spike_enabled").fetchall():
                days = min(28, (now - w["changed_at"]) // DAY - 1)
                if days < 3:
                    continue
                counts = [0] * (days + 1)
                for r in c.execute(
                    "SELECT (?-event_at)/? AS age, count(*) AS n FROM hits "
                    "WHERE watch_id=? AND NOT initial AND event_at>? AND event_at<=? GROUP BY age",
                    (now, DAY, w["id"], now - (days + 1) * DAY, now),
                ):
                    counts[r["age"]] = r["n"]
                today, past = counts[0], counts[1:]
                mean = sum(past) / days
                std = math.sqrt(sum((x - mean) ** 2 for x in past) / days)
                limit = max(w["spike_min"], mean + 3 * max(std, math.sqrt(mean), 1))
                recent = c.execute(
                    "SELECT 1 FROM anomalies WHERE kind='spike' AND watch_id=? AND created_at>?",
                    (w["id"], now - DAY),
                ).fetchone()
                if today < limit or recent:
                    continue
                usual = f"{mean:.1f}".replace(".", ",")
                c.execute(
                    "INSERT INTO anomalies(kind,watch_id,title,detail,created_at) "
                    "VALUES('spike',?,?,?,?)",
                    (
                        w["id"],
                        f"Ungewöhnlich viele Treffer: {w['name']}",
                        f"{today} Treffer in den letzten 24 Stunden. "
                        f"Üblich waren {usual} pro Tag (Schnitt der letzten {days} Tage).",
                        now,
                    ),
                )

    def purge(self, now: int) -> None:
        limit = now - self.settings.retention_days * DAY
        with self.db.tx() as c:
            c.execute("DELETE FROM items WHERE last_seen<?", (limit,))
            c.execute("DELETE FROM anomalies WHERE created_at<?", (limit,))

    @staticmethod
    def _interval(source: sqlite3.Row, watch: sqlite3.Row) -> int:
        minutes: int = watch["interval_min"]
        if source["kind"] == "gdelt":
            # GDELT blickt nur 72 Stunden zurück; seltener abgefragt entstünden Lücken.
            minutes = min(minutes, 1440)
        return minutes * 60

    def due(self, now: int) -> list[tuple[sqlite3.Row, list[sqlite3.Row]]]:
        """Fällige Quellen mit den Suchläufen, für die sie jetzt abgerufen werden."""
        result = []
        for source in self.db.all("SELECT * FROM sources WHERE enabled AND not_before<=?", now):
            links = self.db.all(
                "SELECT w.*, l.last_run FROM links l JOIN watches w ON w.id=l.watch_id "
                "WHERE l.source_id=? AND w.enabled",
                source["id"],
            )
            ready = [
                r
                for r in links
                if r["last_run"] is None or r["last_run"] + self._interval(source, r) <= now
            ]
            if is_search(source):
                ready = [r for r in ready if r["terms"]]
            if ready:
                result.append((source, ready if is_search(source) else links))
        return result


class Engine:
    def __init__(self, db: Database, settings: Settings):
        self.store = Store(db, settings)
        self.settings = settings
        self.heartbeat = time.monotonic()
        self.mailer = mail.Mailer(db, settings)
        self._running: dict[int, asyncio.Task[None]] = {}
        self._slots = asyncio.Semaphore(4)

    async def run(self) -> None:
        next_check = next_purge = 0.0
        async with Fetcher(self.settings) as fetcher:
            try:
                while True:
                    try:
                        self._start_due(fetcher)
                        if time.monotonic() >= next_check:
                            next_check = time.monotonic() + 60
                            now = int(time.time())
                            await asyncio.to_thread(self.store.detect_spikes, now)
                            await self.mailer.send_due(now)
                        if time.monotonic() >= next_purge:
                            next_purge = time.monotonic() + 6 * 3600
                            await asyncio.to_thread(self.store.purge, int(time.time()))
                    except Exception:
                        log.exception("Fehler im Zeitplan")
                    self.heartbeat = time.monotonic()
                    await asyncio.sleep(TICK)
            finally:
                tasks = list(self._running.values())
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    def _start_due(self, fetcher: Fetcher) -> None:
        for source, watches in self.store.due(int(time.time())):
            sid = source["id"]
            if sid not in self._running:
                task = asyncio.create_task(self.run_source(fetcher, source, watches))
                self._running[sid] = task
                task.add_done_callback(functools.partial(self._done, sid))

    def _done(self, source_id: int, _: asyncio.Task[None]) -> None:
        self._running.pop(source_id, None)

    async def run_source(
        self, fetcher: Fetcher, source: sqlite3.Row, watches: list[sqlite3.Row]
    ) -> None:
        async with self._slots:
            error: FetchError | None = None
            validators = None
            try:
                if is_search(source):
                    # Jeder Suchlauf wird einzeln abgeschlossen; ein Fehler trifft nur die übrigen.
                    for w in watches:
                        await self._search(fetcher, source, w)
                        await asyncio.to_thread(
                            self.store.finish, source, [w["id"]], int(time.time()), None
                        )
                    return
                validators = await self._direct(fetcher, source)
            except FetchError as e:
                error = e
            except Exception as e:
                log.exception("Unerwarteter Fehler bei Quelle %s", source["id"])
                error = FetchError(f"Interner Fehler: {type(e).__name__}")
            if error:
                log.warning("Quelle %s: %s", source["id"], error)
            await asyncio.to_thread(
                self.store.finish,
                source,
                [w["id"] for w in watches],
                int(time.time()),
                error,
                validators,
            )

    async def _search(self, fetcher: Fetcher, source: sqlite3.Row, watch: sqlite3.Row) -> None:
        terms = parse(watch["terms"])
        gdelt = source["kind"] == "gdelt"
        try:
            if gdelt:
                urls = extract.gdelt_urls(terms, source["language"])
            else:
                urls = extract.search_feed_urls(source["url"], terms)
        except extract.UnsearchableTerms as e:
            # Liegt am Suchlauf, nicht an der Quelle; die Oberfläche weist beim Speichern darauf hin
            log.warning("Suchlauf %s: %s", watch["id"], e)
            return
        for url in urls:
            if gdelt:
                # Dokumentierte Programmierschnittstelle; robots.txt richtet sich an Crawler.
                r = await self._gdelt(fetcher, url)
                entries = extract.parse_gdelt(r)
            else:
                r = await fetcher.get(url)
                entries = await asyncio.to_thread(extract.parse_feed, r)
            await asyncio.to_thread(self.store.ingest, source, entries, int(time.time()), watch)

    async def _gdelt(self, fetcher: Fetcher, url: str) -> Response:
        """GDELT bricht etwa jede dritte Verbindung ab; der nächste Versuch gelingt meist."""
        for _ in range(2):
            try:
                return await fetcher.get(url, delay=GDELT_DELAY, robots=False)
            except ConnectionFailed as e:
                log.info("GDELT: %s", e)
        return await fetcher.get(url, delay=GDELT_DELAY, robots=False)

    async def _direct(
        self, fetcher: Fetcher, source: sqlite3.Row
    ) -> tuple[str | None, str | None] | None:
        headers = {}
        if source["etag"]:
            headers["If-None-Match"] = source["etag"]
        if source["last_modified"]:
            headers["If-Modified-Since"] = source["last_modified"]
        r = await fetcher.get(source["url"], headers)
        if r.status == 304:
            return None
        now = int(time.time())
        if source["kind"] == "page":
            lines = await asyncio.to_thread(
                extract.page_lines, r, source["selector"], parse(source["ignore"])
            )
            await asyncio.to_thread(self.store.page, source, lines, now)
        else:
            entries = await asyncio.to_thread(extract.parse_feed, r)
            await asyncio.to_thread(self.store.ingest, source, entries, now, None)
        return r.headers.get("etag"), r.headers.get("last-modified")
