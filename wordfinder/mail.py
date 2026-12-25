"""E-Mail-Benachrichtigung je Suchlauf: sofort oder als tägliche Zusammenfassung."""

import asyncio
import logging
import re
import smtplib
import sqlite3
import ssl
from datetime import datetime
from email.message import EmailMessage

from .config import Settings, Smtp
from .db import Database

log = logging.getLogger(__name__)

INSTANT_GAP = 300  # Sofort-Mails bündeln: höchstens eine je Suchlauf in 5 Minuten.
MAX_ENTRIES = 100
ADDRESS = re.compile(r"[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\"]+")


def parse_recipients(text: str) -> list[str]:
    result = [a for a in re.split(r"[\s,;]+", text) if a]
    for a in result:
        if not ADDRESS.fullmatch(a):
            raise ValueError(f"„{a}“ ist keine gültige E-Mail-Adresse.")
    if len(result) > 10:
        raise ValueError("Höchstens 10 Empfänger je Suchlauf.")
    return result


def send(smtp: Smtp, recipients: list[str], subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["From"] = smtp.sender
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = " ".join(subject.split())
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(body)
    context = ssl.create_default_context()
    client: smtplib.SMTP
    if smtp.security == "ssl":
        client = smtplib.SMTP_SSL(smtp.host, smtp.port, timeout=30, context=context)
    else:
        client = smtplib.SMTP(smtp.host, smtp.port, timeout=30)
    with client:
        if smtp.security == "starttls":
            client.starttls(context=context)
        if smtp.user:
            client.login(smtp.user, smtp.password)
        client.send_message(msg)


class Mailer:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings
        self.last_error: str | None = None
        self._retry_at = 0
        self._fails = 0

    def _is_due(self, w: sqlite3.Row, now: int) -> bool:
        if w["notify"] == "instant":
            return bool(w["last_mail"] + INSTANT_GAP <= now)
        local = datetime.fromtimestamp(now, self.settings.timezone)
        slot = local.replace(hour=w["digest_hour"], minute=0, second=0, microsecond=0)
        return bool(w["last_mail"] < slot.timestamp() <= now)

    def recipients(self, w: sqlite3.Row) -> list[str]:
        return parse_recipients(w["recipients"] or self.settings.mail_to)

    async def send_due(self, now: int) -> None:
        if self.settings.smtp is None or now < self._retry_at:
            return
        for w in self.db.all("SELECT * FROM watches WHERE enabled AND notify<>'none'"):
            if self._is_due(w, now):
                try:
                    await asyncio.to_thread(self._send_watch, self.settings.smtp, w, now)
                except (OSError, smtplib.SMTPException, ValueError) as e:
                    self._fails += 1
                    self._retry_at = now + min(60 * 2 ** min(self._fails, 6), 3600)
                    self.last_error = f"{w['name']}: {type(e).__name__}: {e}"
                    log.warning("E-Mail-Versand fehlgeschlagen: %s", self.last_error)

    def _send_watch(self, smtp: Smtp, w: sqlite3.Row, now: int) -> None:
        anomalies = self.db.all(
            "SELECT * FROM anomalies WHERE watch_id=? AND NOT mailed ORDER BY id DESC", w["id"]
        )
        hits = self.db.all(
            "SELECT h.id, h.snippet, h.event_at, i.title, i.url, i.source_name FROM hits h "
            "JOIN items i ON i.id=h.item_id WHERE h.watch_id=? AND NOT h.mailed "
            "ORDER BY h.event_at DESC",
            w["id"],
        )
        if anomalies or hits:
            to = self.recipients(w)
            if not to:
                raise ValueError("kein Empfänger hinterlegt")
            send(smtp, to, *self.compose(w, anomalies, hits))
            self._fails, self.last_error = 0, None
        with self.db.tx() as c:
            c.executemany("UPDATE hits SET mailed=1 WHERE id=?", [(h["id"],) for h in hits])
            c.executemany(
                "UPDATE anomalies SET mailed=1 WHERE id=?", [(a["id"],) for a in anomalies]
            )
            if anomalies or hits or w["notify"] == "daily":
                c.execute("UPDATE watches SET last_mail=? WHERE id=?", (now, w["id"]))

    def compose(
        self, w: sqlite3.Row, anomalies: list[sqlite3.Row], hits: list[sqlite3.Row]
    ) -> tuple[str, str]:
        parts = []
        if hits:
            parts.append("1 neuer Treffer" if len(hits) == 1 else f"{len(hits)} neue Treffer")
        if anomalies:
            n = len(anomalies)
            parts.append("1 Auffälligkeit" if n == 1 else f"{n} Auffälligkeiten")
        out = [f"Suchlauf „{w['name']}“: {' und '.join(parts)}", ""]
        if anomalies:
            out += ["AUFFÄLLIGKEITEN", ""]
            for a in anomalies[:MAX_ENTRIES]:
                out += [a["title"], a["detail"][:1000], a["url"], ""]
        if hits:
            out += ["TREFFER", ""]
            for h in hits[:MAX_ENTRIES]:
                when = datetime.fromtimestamp(h["event_at"], self.settings.timezone)
                out += [h["title"], f"{h['source_name']}, {when:%d.%m.%Y %H:%M}"]
                out += [h["snippet"], h["url"], ""]
        more = max(0, len(hits) - MAX_ENTRIES) + max(0, len(anomalies) - MAX_ENTRIES)
        if more:
            out += [f"… und {more} weitere in der Weboberfläche.", ""]
        if self.settings.public_url:
            out.append(f"Alle Treffer: {self.settings.public_url}/?watch={w['id']}")
        return f"[Wordfinder] {w['name']}: {', '.join(parts)}", "\n".join(out)
