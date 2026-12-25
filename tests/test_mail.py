import dataclasses
import email.policy
import socket
import ssl
from datetime import datetime
from email import message_from_bytes

import pytest
import trustme
from aiosmtpd.controller import Controller
from aiosmtpd.smtp import SMTP, AuthResult
from conftest import NOW

from wordfinder import mail
from wordfinder.config import ConfigError, Smtp, load
from wordfinder.engine import Store
from wordfinder.extract import Entry


class Inbox:
    def __init__(self):
        self.messages = []
        self.fail = False

    async def handle_DATA(self, server, session, envelope):
        if self.fail:
            return "451 später"
        self.messages.append(message_from_bytes(envelope.content, policy=email.policy.default))
        return "250 OK"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def inbox():
    handler = Inbox()
    controller = Controller(handler, hostname="127.0.0.1", port=free_port())
    controller.start()
    handler.port = controller.port
    yield handler
    controller.stop()


@pytest.fixture
def mailer(db, settings, inbox):
    smtp = Smtp("127.0.0.1", inbox.port, "none", "", "", "wf@example.org")
    return mail.Mailer(
        db,
        dataclasses.replace(settings, smtp=smtp, mail_to="std@example.org", public_url="https://w"),
    )


@pytest.fixture
def add(db, settings, make):
    store = Store(db, settings)
    counter = iter(range(1000))

    def add(source, now=NOW):
        n = next(counter)
        store.ingest(
            make.row("sources", source),
            [Entry(f"https://e.org/{n}", f"https://e.org/{n}", f"Geotextil Ü{n}")],
            now,
            None,
        )

    return add


def test_instant_mail_once_and_bundled(run, inbox, mailer, make, add):
    s = make.source()
    make.watch(sources=[s], baseline=1, notify="instant", last_mail=0)
    make.watch(sources=[s], baseline=1, notify="none")
    add(s)
    add(s)
    run(mailer.send_due(NOW))
    run(mailer.send_due(NOW + 400))
    (m,) = inbox.messages
    assert m["Subject"] == "[Wordfinder] Suche: 2 neue Treffer" and m["To"] == "std@example.org"
    body = m.get_content()
    assert "Geotextil Ü0" in body and "https://e.org/1" in body and "https://w/?watch=1" in body
    add(s)
    run(mailer.send_due(NOW + 401))
    assert len(inbox.messages) == 2


def test_daily_mail_at_local_hour(run, inbox, mailer, settings, make, add):
    def at(day, hour, minute=0):
        return int(datetime(2026, 12, day, hour, minute, tzinfo=settings.timezone).timestamp())

    s = make.source()
    make.watch(
        sources=[s],
        baseline=1,
        notify="daily",
        digest_hour=7,
        last_mail=at(20, 15),
        recipients="a@b.de, c@d.de",
    )
    add(s, at(20, 16))
    for when, count in [
        ((20, 23), 0),
        ((21, 6, 59), 0),
        ((21, 7), 1),
        ((21, 8), 1),
        ((22, 7, 1), 1),
    ]:
        run(mailer.send_due(at(*when)))
        assert len(inbox.messages) == count, when
    assert inbox.messages[0]["To"] == "a@b.de, c@d.de"


def test_failed_mail_is_kept_and_retried(run, inbox, mailer, make, add):
    s = make.source()
    make.watch(sources=[s], baseline=1, notify="instant", last_mail=0)
    add(s)
    inbox.fail = True
    run(mailer.send_due(NOW))
    assert "451" in mailer.last_error
    inbox.fail = False
    run(mailer.send_due(NOW + 60))
    assert inbox.messages == []
    run(mailer.send_due(NOW + 121))
    assert len(inbox.messages) == 1 and mailer.last_error is None


def test_large_batch_is_capped(run, inbox, mailer, make, add):
    s = make.source()
    make.watch(sources=[s], baseline=1, notify="instant", last_mail=0)
    for _ in range(105):
        add(s)
    run(mailer.send_due(NOW))
    run(mailer.send_due(NOW + 400))
    (m,) = inbox.messages
    assert "105 neue Treffer" in m["Subject"] and "und 5 weitere" in m.get_content()


def test_starttls_with_login_and_certificate_check(tmp_path, monkeypatch):
    ca = trustme.CA()
    server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(server_context)
    logins = []

    def auth(server, session, envelope, mechanism, data):
        logins.append((data.login, data.password))
        return AuthResult(success=True)

    handler = Inbox()

    class TLSController(Controller):
        def factory(self):
            return SMTP(handler, tls_context=server_context, authenticator=auth, auth_required=True)

    port = free_port()
    controller = TLSController(handler, hostname="localhost", port=port)
    controller.start()
    try:
        smtp = Smtp("localhost", port, "starttls", "u", "geheim", "wf@example.org")
        with pytest.raises(ssl.SSLCertVerificationError):
            mail.send(smtp, ["a@b.de"], "x", "y")
        assert logins == []
        bundle = tmp_path / "ca.pem"
        ca.cert_pem.write_to_path(bundle)
        monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
        mail.send(smtp, ["a@b.de"], "Zeile\r\nBcc: x@y.de", "y")
    finally:
        controller.stop()
    assert logins == [(b"u", b"geheim")]
    assert handler.messages[0]["Subject"] == "Zeile Bcc: x@y.de"
    assert handler.messages[0]["Bcc"] is None


@pytest.mark.parametrize("bad", ["a", "a@b", "a@b.de\nBcc:x", "<a@b.de>"])
def test_bad_recipients(bad):
    with pytest.raises(ValueError):
        mail.parse_recipients(bad)


def test_config(tmp_path):
    secret = tmp_path / "pw"
    secret.write_text("aus-der-datei-gelesen\n")
    s = load({"WF_ADMIN_PASSWORD_FILE": str(secret), "WF_SMTP_HOST": "m", "WF_MAIL_FROM": "a@b.de"})
    assert s.admin_password == "aus-der-datei-gelesen" and s.smtp.port == 587
    assert "aus-der-datei" not in repr(s)
    ok = {"WF_ADMIN_PASSWORD": "x" * 12}
    for bad in (
        {},
        {"WF_ADMIN_PASSWORD": "kurz"},
        ok | {"WF_TIMEZONE": "Mond/Krater"},
        ok | {"WF_SMTP_HOST": "m"},
        ok | {"WF_SMTP_HOST": "m", "WF_SMTP_USER": "a@b.de", "WF_SMTP_SECURITY": "none"},
        ok | {"WF_ALLOWED_PRIVATE_NETS": "quatsch"},
    ):
        with pytest.raises(ConfigError):
            load(bad)
