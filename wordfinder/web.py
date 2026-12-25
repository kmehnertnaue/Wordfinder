"""Weboberfläche: Anmeldung, Treffer, Auffälligkeiten, Suchläufe und Quellen."""

import asyncio
import contextlib
import functools
import hashlib
import hmac
import logging
import secrets
import time
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import cssselect
from fastapi import APIRouter, Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer
from markupsafe import Markup
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import extract, mail
from .config import Settings
from .db import Database
from .engine import Engine, is_search
from .matching import TermError, parse
from .net import FetchError, split_url

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
COOKIE = "wf_session"
SESSION_TTL = 7 * 86400
PAGE_SIZE = 50
MAX_FORM = 200_000
LOGIN_LIMIT = 5
LOGIN_WINDOW = 15 * 60
KINDS = {
    "gdelt": "Weltweite Nachrichtensuche (GDELT)",
    "feed": "RSS-/Atom-Feed",
    "page": "Webseite beobachten",
}
LANGUAGES = {
    "": "Alle Sprachen",
    "german": "Deutsch",
    "english": "Englisch",
    "french": "Französisch",
    "italian": "Italienisch",
    "spanish": "Spanisch",
    "polish": "Polnisch",
    "dutch": "Niederländisch",
}
INTERVALS = {
    15: "alle 15 Minuten",
    30: "alle 30 Minuten",
    60: "jede Stunde",
    180: "alle 3 Stunden",
    360: "alle 6 Stunden",
    720: "alle 12 Stunden",
    1440: "einmal täglich",
    10080: "einmal pro Woche",
}
NOTIFY = {
    "none": "Nur in der Weboberfläche",
    "instant": "Zusätzlich E-Mail, sobald etwas gefunden wird",
    "daily": "Zusätzlich E-Mail, einmal täglich gesammelt",
}
ANOMALIES = {"spike": "Häufung", "change": "Seitenänderung", "failure": "Quelle gestört"}
CSP = (
    "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' data:; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)


class LoginGuard:
    """Bremst Passwort-Raten je Absenderadresse."""

    def __init__(self) -> None:
        self._fails: dict[str, list[float]] = {}

    def blocked(self, ip: str) -> bool:
        limit = time.monotonic() - LOGIN_WINDOW
        recent = [t for t in self._fails.get(ip, []) if t > limit]
        if recent:
            self._fails[ip] = recent
        else:
            self._fails.pop(ip, None)
        return len(recent) >= LOGIN_LIMIT

    def fail(self, ip: str) -> None:
        if len(self._fails) > 10_000:
            self._fails.clear()
        self._fails.setdefault(ip, []).append(time.monotonic())

    def reset(self, ip: str) -> None:
        self._fails.pop(ip, None)


class FormError(Exception):
    pass


async def _fields(request: Request) -> FormData:
    """Formularfelder ohne Datei-Uploads; die kommen in keinem Formular vor."""
    form = await request.form()
    return FormData([(k, v) for k, v in form.multi_items() if isinstance(v, str)])


def _token(csrf: str) -> Markup:
    return Markup('<input type="hidden" name="csrf" value="{}">').format(csrf)


def _action(csrf: str, path: str, label: str, confirm: str = "", cls: str = "") -> Markup:
    """Knopf, der eine Aktion per POST auslöst."""
    return Markup(
        '<form method="post" action="{}" data-confirm="{}">{}<button class="{}">{}</button></form>'
    ).format(path, confirm, _token(csrf), cls, label)


def _signer(db: Database, settings: Settings) -> URLSafeTimedSerializer:
    with db.tx() as c:
        c.execute(
            "INSERT OR IGNORE INTO meta(key,value) VALUES('secret',?)", (secrets.token_hex(32),)
        )
        secret = c.execute("SELECT value FROM meta WHERE key='secret'").fetchone()["value"]
    # Das Passwort fließt ein, damit ein neues Passwort alle alten Sitzungen beendet.
    key = hmac.new(secret.encode(), settings.admin_password.encode(), hashlib.sha256).hexdigest()
    return URLSafeTimedSerializer(key, salt="session")


def _seed(db: Database) -> None:
    with db.tx() as c:
        if c.execute("INSERT OR IGNORE INTO meta VALUES('seeded','1')").rowcount:
            c.executemany(
                "INSERT INTO sources(name,kind,language) VALUES(?,'gdelt',?)",
                [("Nachrichten weltweit, deutsch", "german"), ("Nachrichten weltweit", "")],
            )


def _choice(value: str, options: Any, label: str) -> str:
    if value not in options:
        raise FormError(f"{label}: ungültige Auswahl.")
    return value


def _number(value: str, low: int, high: int, label: str) -> int:
    if not (value.isascii() and value.isdigit() and low <= int(value) <= high):
        raise FormError(f"{label}: bitte eine Zahl von {low} bis {high} angeben.")
    return int(value)


def _name(value: str) -> str:
    value = " ".join(value.split())
    if not 1 <= len(value) <= 100:
        raise FormError("Bitte einen Namen mit höchstens 100 Zeichen angeben.")
    return value


def _terms(value: str, label: str) -> str:
    try:
        parse(value)
    except TermError as e:
        raise FormError(f"{label}: {e}") from e
    return "\n".join(line.strip() for line in value.splitlines() if line.strip())


def create_app(settings: Settings, *, start_engine: bool = True) -> FastAPI:
    db = Database(settings.db_path)
    _seed(db)
    engine = Engine(db, settings)
    signer = _signer(db, settings)
    guard = LoginGuard()

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(engine.run()) if start_engine else None
        yield
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        db.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db = db
    app.state.engine = engine
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    templates = Jinja2Templates(directory=HERE / "templates")

    def when(stamp: int | None) -> str:
        if not stamp:
            return "noch nie"
        return f"{datetime.fromtimestamp(stamp, settings.timezone):%d.%m.%Y %H:%M}"

    templates.env.filters["when"] = when
    templates.env.globals.update(
        KINDS=KINDS,
        LANGUAGES=LANGUAGES,
        INTERVALS=INTERVALS,
        NOTIFY=NOTIFY,
        ANOMALIES=ANOMALIES,
        is_search=is_search,
        mail_ready=settings.smtp is not None,
    )

    # --- Sitzung ---------------------------------------------------------------------------

    def session(request: Request) -> dict[str, str] | None:
        try:
            data: dict[str, str] = signer.loads(
                request.cookies.get(COOKIE, ""), max_age=SESSION_TTL
            )
            return data
        except BadSignature:
            return None

    def render(request: Request, name: str, status: int = 200, **context: Any) -> HTMLResponse:
        current = session(request)
        csrf = current["csrf"] if current else ""
        context["csrf"] = csrf
        context["token"] = functools.partial(_token, csrf)
        context["action"] = functools.partial(_action, csrf)
        if current:
            row = db.one(
                "SELECT (SELECT count(*) FROM hits WHERE NOT seen) AS hits,"
                "(SELECT count(*) FROM anomalies WHERE NOT seen) AS anomalies"
            )
            context["unseen"] = row
            context["mail_error"] = engine.mailer.last_error
        return templates.TemplateResponse(request, name, context, status_code=status)

    def back(path: str, message: str = "") -> RedirectResponse:
        if message:
            path += ("&" if "?" in path else "?") + urlencode({"ok": message})
        return RedirectResponse(path, 303)

    def same_origin(request: Request) -> bool:
        site = request.headers.get("sec-fetch-site")
        if site:
            return site == "same-origin"
        origin = request.headers.get("origin")
        return origin is None or urlsplit(origin).netloc == request.headers.get("host")

    async def require_login(request: Request) -> None:
        current = session(request)
        if current is None:
            raise HTTPException(303, headers={"Location": "/login"})
        if request.method == "POST":
            token = (await request.form()).get("csrf", "")
            if not (
                same_origin(request)
                and isinstance(token, str)
                and hmac.compare_digest(token.encode(), current["csrf"].encode())
            ):
                raise HTTPException(403, "Die Anfrage ist abgelaufen. Bitte die Seite neu laden.")

    @app.middleware("http")
    async def headers(request: Request, call_next: Any) -> Response:
        if request.method == "POST":
            length = request.headers.get("content-length", "")
            if not length.isdecimal() or int(length) > MAX_FORM:
                return Response("Anfrage zu groß", 413)
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(StarletteHTTPException)
    async def on_error(request: Request, e: StarletteHTTPException) -> Response:
        if e.status_code == 303:
            return RedirectResponse("/login", 303)
        texts = {404: "Diese Seite gibt es nicht.", 405: "Das geht hier nicht."}
        message = texts.get(e.status_code, e.detail)
        return render(request, "error.html", e.status_code, message=message)

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        db.one("SELECT 1")
        alive = not start_engine or time.monotonic() - engine.heartbeat < 180
        return JSONResponse({"status": "ok" if alive else "stalled"}, 200 if alive else 503)

    @app.get("/login")
    def login_form(request: Request) -> Response:
        if session(request):
            return RedirectResponse("/", 303)
        return render(request, "login.html")

    @app.post("/login")
    async def login(request: Request, password: str = Form("", max_length=1000)) -> Response:
        ip = request.client.host if request.client else ""
        if not same_origin(request):
            raise HTTPException(403, "Ungültige Herkunft der Anfrage.")
        if guard.blocked(ip):
            message = "Zu viele Fehlversuche. Bitte in 15 Minuten erneut versuchen."
            return render(request, "login.html", 429, error=message)
        if not hmac.compare_digest(password.encode(), settings.admin_password.encode()):
            guard.fail(ip)
            log.warning("Fehlgeschlagene Anmeldung von %s", ip)
            return render(request, "login.html", 401, error="Das Passwort stimmt nicht.")
        guard.reset(ip)
        response = RedirectResponse("/", 303)
        response.set_cookie(
            COOKIE,
            signer.dumps({"csrf": secrets.token_urlsafe(24)}),
            max_age=SESSION_TTL,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
        return response

    r = APIRouter(dependencies=[Depends(require_login)])

    @r.post("/logout")
    def logout() -> Response:
        response = RedirectResponse("/login", 303)
        response.delete_cookie(COOKIE)
        return response

    # --- Treffer ---------------------------------------------------------------------------

    @r.get("/")
    def hits(
        request: Request, watch: str = "", q: str = "", alle: str = "", seite: str = "1"
    ) -> Response:
        where, args = ["1"], []
        if watch.isdecimal():
            where.append("h.watch_id=?")
            args.append(watch)
        if q.strip():
            escaped = q.strip()
            for char in "\\%_":
                escaped = escaped.replace(char, "\\" + char)
            pattern = f"%{escaped}%"
            where.append(
                "(i.title LIKE ? ESCAPE '\\' OR i.summary LIKE ? ESCAPE '\\' "
                "OR i.source_name LIKE ? ESCAPE '\\')"
            )
            args += [pattern] * 3
        if not alle:
            where.append("NOT h.seen")
        base = (
            "FROM hits h JOIN items i ON i.id=h.item_id JOIN watches w ON w.id=h.watch_id WHERE "
            + " AND ".join(where)
        )
        count = db.one(f"SELECT count(*) AS n, max(h.id) AS top {base}", *args)  # noqa: S608
        if count is None:
            raise HTTPException(500)
        pages = max(1, -(-count["n"] // PAGE_SIZE))
        page = min(max(int(seite) if seite.isdecimal() else 1, 1), pages)
        rows = db.all(
            f"SELECT h.*, i.title, i.url, i.source_name, w.name AS watch_name {base} "  # noqa: S608
            "ORDER BY h.event_at DESC, h.id DESC LIMIT ? OFFSET ?",
            *args,
            PAGE_SIZE,
            (page - 1) * PAGE_SIZE,
        )
        params = {"watch": watch, "q": q, "alle": alle}
        return render(
            request,
            "hits.html",
            rows=rows,
            total=count["n"],
            top=count["top"] or 0,
            page=page,
            pages=pages,
            watches=db.all("SELECT id,name FROM watches ORDER BY name COLLATE NOCASE"),
            watch=watch,
            q=q,
            alle=alle,
            query=urlencode({k: v for k, v in params.items() if v}),
        )

    @r.post("/treffer/gelesen")
    def hits_seen(id: str = Form(""), watch: str = Form(""), top: str = Form("")) -> Response:
        with db.tx() as c:
            if id.isdecimal():
                c.execute("UPDATE hits SET seen=1 WHERE id=?", (id,))
            elif top.isdecimal():
                # Nur bis zum angezeigten Stand; inzwischen eingetroffene Treffer bleiben neu.
                sql = "UPDATE hits SET seen=1 WHERE NOT seen AND id<=?"
                if watch.isdecimal():
                    c.execute(sql + " AND watch_id=?", (top, watch))
                else:
                    c.execute(sql, (top,))
        return back(f"/?watch={watch}" if watch.isdecimal() else "/")

    # --- Auffälligkeiten -------------------------------------------------------------------

    @r.get("/auffaelligkeiten")
    def anomalies(request: Request) -> Response:
        rows = db.all(
            "SELECT a.*, w.name AS watch_name FROM anomalies a JOIN watches w ON w.id=a.watch_id "
            "ORDER BY a.seen, a.id DESC LIMIT 200"
        )
        top = max((x["id"] for x in rows), default=0)
        return render(request, "anomalies.html", rows=rows, top=top)

    @r.post("/auffaelligkeiten/gelesen")
    def anomalies_seen(id: str = Form(""), top: str = Form("")) -> Response:
        with db.tx() as c:
            if id.isdecimal():
                c.execute("UPDATE anomalies SET seen=1 WHERE id=?", (id,))
            elif top.isdecimal():
                c.execute("UPDATE anomalies SET seen=1 WHERE id<=?", (top,))
        return back("/auffaelligkeiten")

    # --- Suchläufe -------------------------------------------------------------------------

    def get_row(table: str, row_id: int) -> dict[str, Any]:
        row = db.one(f"SELECT * FROM {table} WHERE id=?", row_id)  # noqa: S608
        if row is None:
            raise HTTPException(404)
        return dict(row)

    @r.get("/suchlaeufe")
    def watches(request: Request) -> Response:
        rows = db.all(
            "SELECT w.*, (SELECT count(*) FROM hits WHERE watch_id=w.id) AS total,"
            "(SELECT count(*) FROM hits WHERE watch_id=w.id AND NOT seen) AS unseen,"
            "(SELECT max(last_run) FROM links WHERE watch_id=w.id) AS last_run,"
            "(SELECT group_concat(s.name, ' · ') FROM links l JOIN sources s ON s.id=l.source_id "
            " WHERE l.watch_id=w.id) AS sources "
            "FROM watches w ORDER BY w.name COLLATE NOCASE"
        )
        return render(request, "watches.html", rows=rows)

    def watch_form(
        request: Request, data: dict[str, Any], chosen: set[int], error: str = ""
    ) -> Response:
        return render(
            request,
            "watch_form.html",
            400 if error else 200,
            data=data,
            chosen=chosen,
            error=error,
            sources=db.all("SELECT * FROM sources ORDER BY name COLLATE NOCASE"),
            default_mail=settings.mail_to,
        )

    @r.get("/suchlaeufe/neu")
    def watch_new(request: Request) -> Response:
        first = db.one("SELECT id FROM sources WHERE kind='gdelt' AND enabled ORDER BY id")
        data = {
            "interval_min": 60,
            "notify": "none",
            "digest_hour": 7,
            "spike_enabled": 1,
            "spike_min": 5,
        }
        return watch_form(request, data, {first["id"]} if first else set())

    @r.get("/suchlaeufe/{watch_id}")
    def watch_edit(request: Request, watch_id: int) -> Response:
        links = db.all("SELECT source_id FROM links WHERE watch_id=?", watch_id)
        return watch_form(request, get_row("watches", watch_id), {x["source_id"] for x in links})

    def validate_watch(form: Any) -> tuple[dict[str, Any], set[int]]:
        known = {s["id"]: s for s in db.all("SELECT * FROM sources")}
        chosen = {int(x) for x in form.getlist("source") if x.isdecimal() and int(x) in known}
        data = {
            "name": _name(form.get("name", "")),
            "terms": _terms(form.get("terms", ""), "Suchbegriffe"),
            "exclude": _terms(form.get("exclude", ""), "Ausschließen"),
            "interval_min": int(
                _choice(form.get("interval_min", ""), {str(i) for i in INTERVALS}, "Abstand")
            ),
            "notify": _choice(form.get("notify", ""), NOTIFY, "Benachrichtigung"),
            "digest_hour": _number(form.get("digest_hour", ""), 0, 23, "Uhrzeit"),
            "spike_enabled": int(form.get("spike_enabled") == "1"),
            "spike_min": _number(form.get("spike_min", ""), 2, 10000, "Mindestzahl"),
        }
        try:
            data["recipients"] = ", ".join(mail.parse_recipients(form.get("recipients", "")))
        except ValueError as e:
            raise FormError(str(e)) from e
        if not chosen:
            raise FormError("Bitte mindestens eine Quelle auswählen.")
        if data["notify"] != "none" and not (data["recipients"] or settings.mail_to):
            raise FormError("Für E-Mails bitte einen Empfänger angeben.")
        if not data["terms"] and any(known[s]["kind"] != "page" for s in chosen):
            raise FormError(
                "Ohne Suchbegriffe lassen sich nur Webseiten beobachten. "
                "Bitte Begriffe eintragen oder die anderen Quellen abwählen."
            )
        if any(is_search(known[s]) for s in chosen):
            try:
                extract.search_feed_urls("", parse(str(data["terms"])))
            except extract.UnsearchableTerms as e:
                raise FormError(str(e)) from e
        return data, chosen

    async def save_watch(request: Request, watch_id: int | None) -> Response:
        form = await _fields(request)
        try:
            data, chosen = validate_watch(form)
        except FormError as e:
            shown: dict[str, Any] = {k: v for k, v in form.items() if k != "source"}
            shown["id"] = watch_id
            for key in ("interval_min", "digest_hour"):
                value = str(shown.get(key, ""))
                shown[key] = int(value) if value.isdecimal() else 0
            shown["spike_enabled"] = shown.get("spike_enabled") == "1"
            sources = {int(str(x)) for x in form.getlist("source") if str(x).isdecimal()}
            return watch_form(request, shown, sources, str(e))
        now = int(time.time())
        await asyncio.to_thread(store_watch, watch_id, data, chosen, now)
        return back("/suchlaeufe", f"Suchlauf „{data['name']}“ ist gespeichert.")

    def store_watch(watch_id: int | None, data: dict[str, Any], chosen: set[int], now: int) -> None:
        with db.tx() as c:
            old = None
            if watch_id is not None:
                old = c.execute("SELECT * FROM watches WHERE id=?", (watch_id,)).fetchone()
                if old is None:
                    raise HTTPException(404)
            linked = {
                x["source_id"]
                for x in c.execute("SELECT source_id FROM links WHERE watch_id=?", (watch_id,))
            }
            reworded = old is None or any(old[k] != data[k] for k in ("terms", "exclude"))
            restart = reworded or linked != chosen
            remail = old is None or any(old[k] != data[k] for k in ("notify", "digest_hour"))
            if old is not None and not remail:
                last_mail = old["last_mail"]
            else:
                # Die erste Tagesmail kommt zur nächsten vollen Uhrzeit, Sofort-Mails ohne Wartezeit
                last_mail = now if data["notify"] == "daily" else 0
            values = data | {
                "changed_at": now if restart or old is None else old["changed_at"],
                "last_mail": last_mail,
            }
            # Die Spaltennamen stammen aus validate_watch, nie aus dem Formular.
            if old is None:
                cols, marks = ",".join(values), ",".join("?" * len(values))
                watch_id = c.execute(
                    f"INSERT INTO watches({cols}) VALUES({marks})",  # noqa: S608
                    tuple(values.values()),
                ).lastrowid
            else:
                sets = ",".join(f"{k}=?" for k in values)
                c.execute(
                    f"UPDATE watches SET {sets} WHERE id=?",  # noqa: S608
                    (*values.values(), watch_id),
                )
                if old["notify"] == "none":
                    # Frisch eingeschaltete E-Mails sollen nicht den ganzen Altbestand senden.
                    c.execute("UPDATE hits SET mailed=1 WHERE watch_id=?", (watch_id,))
                    c.execute("UPDATE anomalies SET mailed=1 WHERE watch_id=?", (watch_id,))
            c.executemany(
                "DELETE FROM links WHERE watch_id=? AND source_id=?",
                [(watch_id, s) for s in linked - chosen],
            )
            c.executemany(
                "INSERT INTO links(watch_id,source_id) VALUES(?,?)",
                [(watch_id, s) for s in chosen - linked],
            )
            if reworded:
                c.execute("UPDATE links SET last_run=NULL,baseline=0 WHERE watch_id=?", (watch_id,))
        if restart and watch_id is not None:
            engine.store.rematch(watch_id, now)

    @r.post("/suchlaeufe/neu")
    async def watch_create(request: Request) -> Response:
        return await save_watch(request, None)

    @r.post("/suchlaeufe/{watch_id}")
    async def watch_update(request: Request, watch_id: int) -> Response:
        return await save_watch(request, watch_id)

    @r.post("/suchlaeufe/{watch_id}/schalten")
    def watch_toggle(watch_id: int) -> Response:
        watch = get_row("watches", watch_id)
        now = int(time.time())
        with db.tx() as c:
            c.execute(
                "UPDATE watches SET enabled=?,changed_at=? WHERE id=?",
                (not watch["enabled"], now, watch_id),
            )
            if not watch["enabled"]:
                c.execute("UPDATE links SET last_run=NULL,baseline=0 WHERE watch_id=?", (watch_id,))
        if not watch["enabled"]:
            engine.store.rematch(watch_id, now)
        return back("/suchlaeufe")

    @r.post("/suchlaeufe/{watch_id}/starten")
    def watch_run(watch_id: int) -> Response:
        watch = get_row("watches", watch_id)
        with db.tx() as c:
            c.execute("UPDATE links SET last_run=NULL WHERE watch_id=?", (watch_id,))
            c.execute(
                "UPDATE sources SET not_before=0 WHERE id IN "
                "(SELECT source_id FROM links WHERE watch_id=?)",
                (watch_id,),
            )
        return back("/suchlaeufe", f"Suchlauf „{watch['name']}“ startet in wenigen Sekunden.")

    @r.post("/suchlaeufe/{watch_id}/loeschen")
    def watch_delete(watch_id: int) -> Response:
        watch = get_row("watches", watch_id)
        with db.tx() as c:
            c.execute("DELETE FROM watches WHERE id=?", (watch_id,))
        return back("/suchlaeufe", f"Suchlauf „{watch['name']}“ ist gelöscht.")

    @r.post("/testmail")
    async def test_mail(to: str = Form("")) -> Response:
        try:
            if settings.smtp is None:
                raise ValueError("Es ist kein Mailserver eingerichtet.")
            recipients = mail.parse_recipients(to or settings.mail_to)
            if not recipients:
                raise ValueError("Bitte einen Empfänger angeben.")
            text = "Der E-Mail-Versand von Wordfinder funktioniert."
            await asyncio.to_thread(mail.send, settings.smtp, recipients, "[Wordfinder] Test", text)
        except (OSError, ValueError, mail.smtplib.SMTPException) as e:
            return back("/suchlaeufe?" + urlencode({"fehler": f"Test-E-Mail: {e}"[:500]}))
        return back("/suchlaeufe", "Die Test-E-Mail ist verschickt.")

    # --- Quellen ---------------------------------------------------------------------------

    @r.get("/quellen")
    def sources(request: Request) -> Response:
        rows = db.all(
            "SELECT s.*, (SELECT group_concat(w.name, ' · ') FROM links l "
            "JOIN watches w ON w.id=l.watch_id WHERE l.source_id=s.id) AS watches "
            "FROM sources s ORDER BY s.name COLLATE NOCASE"
        )
        return render(request, "sources.html", rows=rows)

    @r.get("/quellen/neu")
    def source_new(request: Request, art: str = "feed") -> Response:
        if art not in KINDS:
            raise HTTPException(404)
        return render(request, "source_form.html", data={"kind": art})

    @r.get("/quellen/{source_id}")
    def source_edit(request: Request, source_id: int) -> Response:
        return render(request, "source_form.html", data=get_row("sources", source_id))

    def validate_source(form: Any, kind: str) -> dict[str, Any]:
        data = {"name": _name(form.get("name", ""))}
        if kind == "gdelt":
            data["language"] = _choice(form.get("language", ""), LANGUAGES, "Sprache")
            return data
        url = form.get("url", "").strip()
        if len(url) > 2000:
            raise FormError("Die Adresse ist zu lang.")
        try:
            split_url(url)
        except FetchError as e:
            raise FormError(str(e)) from e
        data["url"] = url
        if kind == "page":
            selector = form.get("selector", "").strip()
            if selector:
                try:
                    cssselect.HTMLTranslator().css_to_xpath(selector[:500])
                except cssselect.SelectorError as e:
                    raise FormError(f"CSS-Selektor: {e}") from e
            data["selector"] = selector[:500]
            data["ignore"] = _terms(form.get("ignore", ""), "Ignorieren")
        return data

    async def save_source(request: Request, source_id: int | None) -> Response:
        form = await _fields(request)
        old = get_row("sources", source_id) if source_id is not None else None
        kind = old["kind"] if old else str(form.get("kind", ""))
        if kind not in KINDS:
            raise HTTPException(400, "Unbekannte Art von Quelle.")
        try:
            data = validate_source(form, kind)
            if old and kind == "feed" and is_search(old) != ("{query}" in data["url"]):
                raise FormError("Bitte für Adressen mit {query} eine eigene Quelle anlegen.")
        except FormError as e:
            shown = dict(form) | {"id": source_id, "kind": kind}
            return render(request, "source_form.html", 400, data=shown, error=str(e))
        with db.tx() as c:
            if old is None:
                values = data | {"kind": kind}
                cols, marks = ",".join(values), ",".join("?" * len(values))
                c.execute(
                    f"INSERT INTO sources({cols}) VALUES({marks})",  # noqa: S608
                    tuple(values.values()),
                )
            else:
                sets = ",".join(f"{k}=?" for k in data)
                c.execute(
                    f"UPDATE sources SET {sets} WHERE id=?",  # noqa: S608
                    (*data.values(), source_id),
                )
                if any(old[k] != data[k] for k in data if k != "name"):
                    c.execute(
                        "UPDATE sources SET revision=revision+1,etag=NULL,last_modified=NULL,"
                        "snapshot=NULL,last_ok=NULL,last_error=NULL,fail_count=0,not_before=0 "
                        "WHERE id=?",
                        (source_id,),
                    )
                    c.execute(
                        "UPDATE links SET last_run=NULL,baseline=0 WHERE source_id=?", (source_id,)
                    )
        return back("/quellen", f"Quelle „{data['name']}“ ist gespeichert.")

    @r.post("/quellen/neu")
    async def source_create(request: Request) -> Response:
        return await save_source(request, None)

    @r.post("/quellen/{source_id}")
    async def source_update(request: Request, source_id: int) -> Response:
        return await save_source(request, source_id)

    @r.post("/quellen/{source_id}/schalten")
    def source_toggle(source_id: int) -> Response:
        get_row("sources", source_id)
        with db.tx() as c:
            c.execute(
                "UPDATE sources SET enabled=NOT enabled,not_before=0 WHERE id=?", (source_id,)
            )
        return back("/quellen")

    @r.post("/quellen/{source_id}/loeschen")
    def source_delete(source_id: int) -> Response:
        source = get_row("sources", source_id)
        with db.tx() as c:
            c.execute("DELETE FROM sources WHERE id=?", (source_id,))
        return back("/quellen", f"Quelle „{source['name']}“ ist gelöscht.")

    app.include_router(r)
    return app
