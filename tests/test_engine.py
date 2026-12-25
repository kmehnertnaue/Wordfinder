import pytest
from conftest import NOW

from wordfinder.engine import DAY, Engine
from wordfinder.extract import Entry
from wordfinder.net import ConnectionFailed, Fetcher, FetchError, Response


def entry(n, title="Geotextil Nachricht", published=None, summary=""):
    return Entry(f"https://e.org/{n}", f"https://e.org/{n}", f"{title} {n}", summary, published)


def hits(db, watch):
    return db.all(
        "SELECT h.*, i.title FROM hits h JOIN items i ON i.id=h.item_id WHERE watch_id=? "
        "ORDER BY h.id",
        watch,
    )


def ingest(store, make, source, entries, now=NOW, watch=None):
    store.ingest(make.row("sources", source), entries, now, watch and make.row("watches", watch))


def test_first_fetch_is_baseline_then_new_hits(store, make, db):
    s = make.source()
    w = make.watch(sources=[s])
    ingest(store, make, s, [entry(1), entry(2, "Anderes")])
    store.finish(make.row("sources", s), [w], NOW, None)
    ingest(store, make, s, [entry(1), entry(3)], NOW + 60)
    assert [(h["title"], h["initial"], h["mailed"]) for h in hits(db, w)] == [
        ("Geotextil Nachricht 1", 1, 1),
        ("Geotextil Nachricht 3", 0, 0),
    ]


def test_same_item_from_second_source_reaches_other_watch(store, make, db):
    a, b = make.source(), make.source()
    wa, wb = make.watch(sources=[a]), make.watch(sources=[b])
    ingest(store, make, a, [entry(1)])
    ingest(store, make, b, [entry(1)])
    assert len(hits(db, wa)) == len(hits(db, wb)) == 1


def test_syndicated_title_counts_once(store, make, db):
    s = make.source()
    w = make.watch(sources=[s], baseline=1)
    long = "Geotextil sichert die neue Deponie bei Lübbecke"
    es = [Entry(f"https://{h}.de/x", f"https://{h}.de/x", long) for h in "abc"]
    ingest(store, make, s, es)
    ingest(store, make, s, es)
    assert [h["duplicates"] for h in hits(db, w)] == [2]


def test_exclude_and_disabled(store, make, db):
    s = make.source()
    w = make.watch(sources=[s], exclude="Stellenanzeige")
    off = make.watch(sources=[s], enabled=0)
    ingest(store, make, s, [entry(1, summary="stellenanzeige"), entry(2)])
    assert len(hits(db, w)) == 1 and hits(db, off) == []


def test_search_results_are_trusted_but_only_for_their_watch(store, make, db):
    s = make.source("gdelt", "")
    a, b = make.watch("Deponie", [s]), make.watch("Tunnel", [s])
    ingest(store, make, s, [entry(1, "Volltexttreffer")], watch=a)
    assert len(hits(db, a)) == 1 and hits(db, b) == []
    ingest(store, make, s, [entry(1, "Volltexttreffer")], watch=b)
    assert len(hits(db, b)) == 1


def test_result_discarded_when_config_changed_meanwhile(store, make, db):
    s = make.source()
    w = make.watch(sources=[s])
    stale = make.row("sources", s)
    with db.tx() as c:
        c.execute("UPDATE sources SET revision=1")
    store.ingest(stale, [entry(1)], NOW, None)
    store.finish(stale, [w], NOW, None)
    store.page(stale, ["Text"], NOW)
    row = make.row("sources", s)
    assert hits(db, w) == [] and row["last_ok"] is None and row["snapshot"] is None


def test_rematch_uses_stored_items(store, make, db):
    s = make.source(last_ok=NOW)
    ingest(store, make, s, [entry(1), entry(2, "Tunnel")])
    w = make.watch("Tunnel", [s])
    store.rematch(w, NOW)
    assert [h["initial"] for h in hits(db, w)] == [1]
    assert db.one("SELECT baseline FROM links WHERE watch_id=?", w)["baseline"] == 1
    with db.tx() as c:
        c.execute("UPDATE watches SET exclude='tunnel'")
    store.rematch(w, NOW)
    assert hits(db, w) == []


def test_old_entries_do_not_return_after_purge(store, make, db):
    s = make.source()
    w = make.watch(sources=[s], baseline=1)
    ingest(store, make, s, [entry(1, published=NOW - 200 * DAY), entry(2, published=NOW)])
    assert len(hits(db, w)) == 1
    store.purge(NOW + 181 * DAY)
    assert hits(db, w) == [] and db.all("SELECT * FROM items") == []


def test_page_changes(store, make, db):
    s = make.source("page")
    w = make.watch("Geotextil*", [s])
    store.page(make.row("sources", s), ["Geotextil alt", "Preis 12 €"], NOW)
    store.finish(make.row("sources", s), [w], NOW, None)
    assert [h["initial"] for h in hits(db, w)] == [1]
    assert db.all("SELECT * FROM anomalies") == []
    store.page(make.row("sources", s), ["Preis 12 €", "Geotextil alt"], NOW + 1)
    assert db.all("SELECT * FROM anomalies") == []
    store.page(make.row("sources", s), ["Geotextil alt", "Preis 13 €"], NOW + 2)
    (a,) = db.all("SELECT * FROM anomalies")
    assert a["detail"] == "+ Preis 13 €\n− Preis 12 €"
    assert len(hits(db, w)) == 1
    store.page(
        make.row("sources", s), ["Geotextil alt", "Preis 13 €", "Neue Geotextilien"], NOW + 3
    )
    assert len(hits(db, w)) == 2


def fill(store, make, s, start, per_day, days):
    n = 0
    for d in range(days):
        for _ in range(per_day):
            n += 1
            when = start + d * DAY + n
            ingest(store, make, s, [entry(f"{d}-{n}", f"Geotextil {n}", when)], when + 1)


@pytest.mark.parametrize(("burst", "expected"), [(5, 0), (30, 1)])
def test_spikes(store, make, db, burst, expected):
    s = make.source()
    make.watch(sources=[s], baseline=1, changed_at=NOW)
    fill(store, make, s, NOW, 3, 10)
    now = NOW + 11 * DAY
    ingest(
        store,
        make,
        s,
        [entry(f"b{i}", f"Geotextil b{i}", now - 100) for i in range(burst)],
        now - 50,
    )
    store.detect_spikes(now)
    store.detect_spikes(now + 60)
    rows = db.all("SELECT * FROM anomalies WHERE kind='spike'")
    assert len(rows) == expected


def test_no_spike_without_history_or_from_baseline(store, make, db):
    s = make.source()
    make.watch(sources=[s], baseline=1, changed_at=NOW)
    ingest(store, make, s, [entry(i, published=NOW) for i in range(50)])
    store.detect_spikes(NOW + DAY // 2)
    assert db.all("SELECT * FROM anomalies") == []
    old = make.watch("Nachricht", [s], changed_at=NOW - 20 * DAY)
    store.rematch(old, NOW)
    ingest(store, make, s, [entry(f"x{i}", published=NOW) for i in range(50)])
    store.detect_spikes(NOW + 10)
    assert db.all("SELECT * FROM anomalies WHERE watch_id=?", old) == []


@pytest.mark.parametrize(("kind", "limit"), [("feed", 5), ("gdelt", 8)])
def test_failures_back_off_and_alert_once(store, make, db, kind, limit):
    s = make.source(kind)
    w = make.watch(sources=[s])
    for i in range(limit + 1):
        store.finish(
            make.row("sources", s), [w], NOW, FetchError("kaputt", 9000 if i == 0 else None)
        )
        if i == 0:
            assert make.row("sources", s)["not_before"] == NOW + 9000
        failures = db.all("SELECT * FROM anomalies WHERE kind='failure'")
        assert len(failures) == (i + 1 >= limit)
    assert make.row("sources", s)["not_before"] == NOW + min(300 * 2**limit, 12 * 3600)
    assert store.due(NOW + 1) == []
    store.finish(make.row("sources", s), [w], NOW + 9000, None)
    row = make.row("sources", s)
    assert (row["fail_count"], row["last_error"], row["not_before"]) == (0, None, 0)


def test_due_follows_interval_per_watch(store, make):
    s, g = make.source(), make.source("gdelt", "")
    fast = make.watch(sources=[s, g], interval_min=15)
    slow = make.watch(sources=[s, g], interval_min=1440)
    for x in (s, g):
        store.finish(make.row("sources", x), [fast, slow], NOW, None)
    assert store.due(NOW + 14 * 60) == []
    due = {src["id"]: {w["id"] for w in ws} for src, ws in store.due(NOW + 15 * 60)}
    assert due == {s: {fast, slow}, g: {fast}}


def test_weekly_watch_still_asks_gdelt_daily(store, make):
    s, g = make.source(), make.source("gdelt", "")
    w = make.watch(sources=[s, g], interval_min=10080)
    for x in (s, g):
        store.finish(make.row("sources", x), [w], NOW, None)
    assert [src["id"] for src, _ in store.due(NOW + DAY)] == [g]


RSS = '<rss version="2.0"><channel><title>x</title>{}</channel></rss>'
ITEM = "<item><title>{0}</title><link>https://e.org/{0}</link></item>"


def test_full_run_with_real_server(run, settings, db, make, site):
    engine = Engine(db, settings)

    def feed(req):
        if req.headers.get("If-None-Match") == '"1"':
            return (304, {}, b"")
        return (200, {"ETag": '"1"'}, RSS.format(ITEM.format("Geotextil")).encode())

    def search(req):
        return (200, {}, RSS.format(ITEM.format("Volltext")).encode())

    site.routes["/feed"] = feed
    site.routes["/suche"] = search
    s = make.source(url=site.url + "/feed")
    q = make.source(url=site.url + "/suche?q={query}")
    w = make.watch("Geotextil\n*nurlokal", [s, q])

    async def once():
        async with Fetcher(settings) as f:
            for source, watches in engine.store.due(2_000_000_000):
                await engine.run_source(f, source, watches)

    run(once())
    run(once())
    assert sorted(h["title"] for h in hits(db, w)) == ["Geotextil", "Volltext"]
    assert make.row("sources", s)["last_error"] is None
    feed_calls = [h for p, h in site.requests if p == "/feed"]
    assert feed_calls[1]["If-None-Match"] == '"1"'
    assert feed_calls[0]["User-Agent"] == settings.user_agent
    site.routes["/feed"] = (500, {}, b"")
    run(once())
    assert make.row("sources", s)["last_error"] == "Der Server antwortet mit HTTP 500."


@pytest.mark.parametrize(
    ("errors", "calls", "ok"),
    [
        ([ConnectionFailed("x")] * 2, 3, True),
        ([ConnectionFailed("x")] * 3, 3, False),
        ([FetchError("HTTP 429")], 1, False),
    ],
)
def test_gdelt_retries_only_broken_connections(run, settings, db, make, errors, calls, ok):
    s = make.source("gdelt", "", language="german")
    w = make.watch(sources=[s])
    left, seen = list(errors), []

    class Fake:
        async def get(self, url, **kw):
            seen.append(kw)
            if left:
                raise left.pop()
            return Response(200, url, b'{"articles":[{"url":"https://a.de/1","title":"T"}]}')

    engine = Engine(db, settings)
    run(engine.run_source(Fake(), make.row("sources", s), [make.row("watches", w)]))
    assert len(seen) == calls and all(kw["delay"] >= 5 for kw in seen)
    assert (len(hits(db, w)) == 1) is ok
    assert (make.row("sources", s)["last_error"] is None) is ok
