import dataclasses
import re

import pytest
from conftest import PASSWORD
from starlette.testclient import TestClient

from wordfinder.extract import Entry
from wordfinder.web import create_app

WATCH = {
    "name": "Vlies",
    "terms": "Geotextil*",
    "exclude": "",
    "interval_min": "60",
    "notify": "none",
    "recipients": "",
    "digest_hour": "7",
    "spike_enabled": "1",
    "spike_min": "5",
    "source": ["1"],
}


@pytest.fixture
def app(settings):
    return create_app(settings, start_engine=False)


@pytest.fixture
def anon(app):
    with TestClient(app, follow_redirects=False) as c:
        yield c


@pytest.fixture
def client(anon):
    assert anon.post("/login", data={"password": PASSWORD}).status_code == 303
    csrf = re.search(r'name="csrf" value="([^"]+)"', anon.get("/quellen").text).group(1)
    anon.submit = lambda path, **data: anon.post(path, data={"csrf": csrf} | data)
    return anon


PAGES = ["/", "/auffaelligkeiten", "/suchlaeufe", "/suchlaeufe/neu", "/quellen", "/quellen/1"]


@pytest.mark.parametrize("path", PAGES)
def test_everything_needs_login(anon, path):
    r = anon.get(path)
    assert (r.status_code, r.headers["location"]) == (303, "/login")


def test_every_route_but_login_and_health_is_protected(app, anon):
    for path in [
        "/logout", "/treffer/gelesen", "/auffaelligkeiten/gelesen", "/testmail",
        "/suchlaeufe/neu", "/suchlaeufe/1", "/suchlaeufe/1/schalten", "/suchlaeufe/1/starten",
        "/suchlaeufe/1/loeschen", "/quellen/neu", "/quellen/1", "/quellen/1/schalten",
        "/quellen/1/loeschen",
    ]:  # fmt: skip
        r = anon.post(path, data={"a": "b"})
        assert (r.status_code, r.headers["location"]) == (303, "/login"), path
    assert anon.get("/healthz").status_code == 200


@pytest.mark.parametrize("path", PAGES + ["/suchlaeufe/neu", "/quellen/neu?art=page"])
def test_pages_render(client, path):
    r = client.get(path)
    assert r.status_code == 200 and "script-src 'self'" in r.headers["content-security-policy"]


def test_csrf_and_foreign_origin(client):
    assert client.post("/quellen/1/loeschen", data={"csrf": "falsch"}).status_code == 403
    assert client.post("/quellen/1/loeschen", data={"x": "y"}).status_code == 403
    client.headers["Origin"] = "https://boese.example"
    assert client.submit("/quellen/1/loeschen").status_code == 403
    client.headers["Origin"] = "http://testserver"
    assert client.submit("/quellen/1/loeschen").status_code == 303


def test_login_throttle_and_cookie_flags(anon):
    r = anon.post("/login", data={"password": PASSWORD})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" not in cookie
    for _ in range(5):
        assert anon.post("/login", data={"password": "nö"}).status_code == 401
    assert anon.post("/login", data={"password": PASSWORD}).status_code == 429


def test_secure_cookie_with_https(app):
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        assert (
            "secure" in c.post("/login", data={"password": PASSWORD}).headers["set-cookie"].lower()
        )


def test_new_password_ends_sessions(client, settings):
    cookie = client.cookies["wf_session"]
    other = create_app(
        dataclasses.replace(settings, admin_password="ein-anderes-passwort"), start_engine=False
    )
    with TestClient(other, follow_redirects=False, cookies={"wf_session": cookie}) as c:
        assert c.get("/").status_code == 303


def test_oversized_post(anon):
    assert anon.post("/login", content=b"x" * 300_000).status_code == 413


def test_watch_life_cycle(client, app):
    db, store = app.state.db, app.state.engine.store
    client.submit("/quellen/neu", kind="feed", name="Feed", url="https://e.org/f")
    source = db.one("SELECT * FROM sources WHERE kind='feed'")
    form = WATCH | {"source": [str(source["id"])]}
    assert client.submit("/suchlaeufe/neu", **form).status_code == 303
    evil = Entry("k1", "https://e.org/1", "Geotextil <script>alert(1)</script>", "Tunnelbau")
    store.ingest(source, [evil, Entry("k2", "https://e.org/2", "Tunnel")], 1_790_000_000, None)
    store.finish(source, [1], 1_790_000_000, None)
    page = client.get("/").text
    assert "&lt;script&gt;" in page and "<script>alert" not in page and "Bestand" in page

    # Umbenennen lässt den Verlauf unberührt, neue Begriffe greifen sofort auf den Bestand.
    before = db.one("SELECT changed_at FROM watches")["changed_at"]
    client.submit("/suchlaeufe/1", **form | {"name": "Neu"})
    assert db.one("SELECT changed_at FROM watches")["changed_at"] == before
    client.submit("/suchlaeufe/1", **form | {"terms": "Geotextil*\r\nTunnel*"})
    assert db.one("SELECT count(*) n FROM hits")["n"] == 2

    assert "Tunnelbau" not in client.get("/?q=nichtda&watch=1").text
    assert "Tunnelbau" in client.get("/?q=tunnelbau&watch=1").text
    client.submit("/treffer/gelesen", top="1", watch="1")
    assert db.one("SELECT count(*) n FROM hits WHERE NOT seen")["n"] == 1
    for path in ("schalten", "schalten", "starten", "loeschen"):
        assert client.submit(f"/suchlaeufe/1/{path}").status_code == 303
    assert db.all("SELECT * FROM hits") == [] and db.all("SELECT * FROM links") == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"name": " "}, "Namen"),
        ({"terms": "*"}, "kein Wort"),
        ({"terms": ""}, "nur Webseiten"),
        ({"terms": "*bahn"}, "Suchdienste"),
        ({"source": []}, "mindestens eine Quelle"),
        ({"source": ["99"]}, "mindestens eine Quelle"),
        ({"notify": "daily"}, "Empfänger"),
        ({"notify": "daily", "recipients": "quatsch"}, "keine gültige"),
        ({"interval_min": "1"}, "Abstand"),
        ({"spike_min": "-1"}, "Mindestzahl"),
    ],
)
def test_watch_errors_keep_input(client, app, change, message):
    r = client.submit("/suchlaeufe/neu", **WATCH | {"exclude": "behalten"} | change)
    assert r.status_code == 400 and message in r.text and "behalten" in r.text
    assert app.state.db.all("SELECT * FROM watches") == []


def test_turning_mail_on_skips_backlog(client, app):
    db, store = app.state.db, app.state.engine.store
    client.submit("/suchlaeufe/neu", **WATCH)
    source = db.one("SELECT * FROM sources WHERE id=1")
    store.finish(source, [1], 1, None)
    watch = db.one("SELECT * FROM watches")
    store.ingest(source, [Entry("k", "https://e.org", "Geotextil")], 1_790_000_000, watch)
    assert db.one("SELECT mailed FROM hits")["mailed"] == 0
    client.submit("/suchlaeufe/1", **WATCH | {"notify": "instant", "recipients": "a@b.de"})
    assert db.one("SELECT mailed FROM hits")["mailed"] == 1


@pytest.mark.parametrize(
    "data",
    [
        {"kind": "feed", "name": "x", "url": "file:///etc/passwd"},
        {"kind": "feed", "name": "x", "url": "https://u:p@e.org/"},
        {"kind": "page", "name": "x", "url": "https://e.org", "selector": "a[["},
        {"kind": "gdelt", "name": "x", "language": "klingonisch"},
        {"kind": "anders", "name": "x"},
    ],
)
def test_source_errors(client, data):
    assert client.submit("/quellen/neu", **data).status_code == 400


def test_changing_source_resets_state(client, app):
    db = app.state.db
    client.submit("/quellen/neu", kind="page", name="P", url="https://e.org")
    with db.tx() as c:
        c.execute("UPDATE sources SET snapshot='alt',etag='1',last_ok=1 WHERE id=3")
    form = {"kind": "page", "name": "Umbenannt", "url": "https://e.org"}
    client.submit("/quellen/3", **form)
    assert db.one("SELECT * FROM sources WHERE id=3")["snapshot"] == "alt"
    client.submit("/quellen/3", **form | {"ignore": "Stand"})
    row = db.one("SELECT * FROM sources WHERE id=3")
    assert (row["snapshot"], row["etag"], row["revision"]) == (None, None, 1)


def test_missing_things(client):
    for path in ("/gibtsnicht", "/suchlaeufe/99", "/quellen/99"):
        assert client.get(path).status_code == 404
    for query in ("seite=0", "seite=999", "seite=x", "watch=x", "q=%25%27", "watch=99&alle=1"):
        assert client.get("/?" + query).status_code == 200


def test_restart_keeps_data_and_deleted_defaults(client, app, settings):
    client.submit("/quellen/1/loeschen")
    again = create_app(settings, start_engine=False)
    assert len(again.state.db.all("SELECT * FROM sources")) == 1


def test_engine_runs_and_stops(settings):
    with TestClient(create_app(settings)) as c:
        assert c.get("/healthz").json() == {"status": "ok"}
        c.app.state.engine.heartbeat -= 1000
        assert c.get("/healthz").status_code == 503


@pytest.mark.parametrize(("notify", "waits"), [("instant", False), ("daily", True)])
def test_first_mail_timing(client, app, notify, waits):
    client.submit("/suchlaeufe/neu", **WATCH | {"notify": notify, "recipients": "a@b.de"})
    assert bool(app.state.db.one("SELECT last_mail FROM watches")["last_mail"]) is waits
