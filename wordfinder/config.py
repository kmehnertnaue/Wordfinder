"""Konfiguration aus Umgebungsvariablen (Präfix WF_).

Geheimnisse lassen sich statt direkt auch über <NAME>_FILE als Datei übergeben (Docker Secrets).
"""

import ipaddress
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Smtp:
    host: str
    port: int
    security: str
    user: str
    password: str = field(repr=False)
    sender: str


@dataclass(frozen=True)
class Settings:
    admin_password: str = field(repr=False)
    data_dir: Path
    timezone: ZoneInfo
    retention_days: int = 180
    user_agent: str = "Wordfinder/0.1"
    outbound_proxy: str | None = field(default=None, repr=False)
    allowed_private_nets: tuple[Network, ...] = ()
    host_delay: float = 2.0
    smtp: Smtp | None = None
    mail_to: str = ""
    public_url: str = ""

    @property
    def db_path(self) -> Path:
        return self.data_dir / "wordfinder.db"


def _secret(env: Mapping[str, str], name: str) -> str:
    file = env.get(f"{name}_FILE")
    if file:
        try:
            return Path(file).read_text(encoding="utf-8").strip()
        except OSError as e:
            raise ConfigError(f"{name}_FILE ist nicht lesbar: {e}") from e
    return env.get(name, "").strip()


def _smtp(env: Mapping[str, str]) -> Smtp | None:
    host = env.get("WF_SMTP_HOST", "").strip()
    if not host:
        return None
    security = env.get("WF_SMTP_SECURITY") or "starttls"
    ports = {"starttls": 587, "ssl": 465, "none": 25}
    if security not in ports:
        raise ConfigError("WF_SMTP_SECURITY muss starttls, ssl oder none sein.")
    user = env.get("WF_SMTP_USER", "").strip()
    password = _secret(env, "WF_SMTP_PASSWORD")
    if user and security == "none":
        raise ConfigError("SMTP-Anmeldung ohne Verschlüsselung ist nicht erlaubt.")
    sender = env.get("WF_MAIL_FROM", "").strip() or user
    if "@" not in sender:
        raise ConfigError("WF_MAIL_FROM fehlt oder ist keine E-Mail-Adresse.")
    try:
        port = int(env.get("WF_SMTP_PORT") or ports[security])
    except ValueError as e:
        raise ConfigError("WF_SMTP_PORT ist keine Zahl.") from e
    return Smtp(host, port, security, user, password, sender)


def load(env: Mapping[str, str] = os.environ) -> Settings:
    password = _secret(env, "WF_ADMIN_PASSWORD")
    if len(password) < 12:
        raise ConfigError(
            "WF_ADMIN_PASSWORD (oder WF_ADMIN_PASSWORD_FILE) fehlt oder ist kürzer als 12 Zeichen."
        )
    try:
        nets = tuple(
            ipaddress.ip_network(n.strip())
            for n in env.get("WF_ALLOWED_PRIVATE_NETS", "").split(",")
            if n.strip()
        )
        retention = int(env.get("WF_RETENTION_DAYS") or 180)
        tz = ZoneInfo(env.get("WF_TIMEZONE") or "Europe/Berlin")
    except (ValueError, KeyError) as e:
        raise ConfigError(f"Ungültige Konfiguration: {e}") from e
    if retention < 30:
        raise ConfigError("WF_RETENTION_DAYS muss mindestens 30 sein.")
    return Settings(
        admin_password=password,
        data_dir=Path(env.get("WF_DATA_DIR") or "data"),
        timezone=tz,
        retention_days=retention,
        user_agent=env.get("WF_USER_AGENT") or "Wordfinder/0.1",
        outbound_proxy=env.get("WF_OUTBOUND_PROXY") or None,
        allowed_private_nets=nets,
        smtp=_smtp(env),
        mail_to=env.get("WF_MAIL_TO", "").strip(),
        public_url=env.get("WF_PUBLIC_URL", "").strip().rstrip("/"),
    )
