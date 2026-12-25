"""HTTP-Abrufe mit SSRF-Schutz, robots.txt, Größenlimit und Mindestabstand je Host."""

import asyncio
import errno
import ipaddress
import re
import socket
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import aiohttp
from protego import Protego

from .config import Settings

MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5
ALLOWED_PORTS = {80, 443, 8080, 8443}
ROBOTS_TTL = 24 * 3600
TIMEOUT = aiohttp.ClientTimeout(total=45, connect=15)
# Übergangsnetze, die eine IPv4-Adresse einbetten und so auf interne Ziele zeigen könnten.
EMBEDDING_NETS = tuple(
    ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")
)


class FetchError(Exception):
    """Abruf fehlgeschlagen; der Text ist für die Oberfläche bestimmt."""

    def __init__(self, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class ConnectionFailed(FetchError):
    """Keine Antwort erhalten; ein baldiger zweiter Versuch kann gelingen."""


class BlockedAddress(OSError):
    pass


@dataclass
class Response:
    status: int
    url: str
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def charset(self) -> str | None:
        m = re.search(r"charset=[\"']?([\w.:-]+)", self.headers.get("content-type", ""), re.I)
        return m.group(1) if m else None


def split_url(url: str) -> tuple[str, str, int]:
    """Prüft die Form einer URL und gibt (Schema, Host, Port) zurück."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        raise FetchError("Die Adresse ist ungültig.") from e
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise FetchError("Die Adresse muss mit http:// oder https:// beginnen.")
    if parts.username is not None or parts.password is not None:
        raise FetchError("Zugangsdaten in der Adresse sind nicht erlaubt.")
    return parts.scheme, parts.hostname, port or (443 if parts.scheme == "https" else 80)


def _retry_after(value: str | None) -> int | None:
    if not value:
        return None
    if value.strip().isdigit():
        seconds = int(value)
    else:
        try:
            seconds = int(parsedate_to_datetime(value).timestamp() - time.time())
        except ValueError:
            return None
    return min(max(seconds, 0), 24 * 3600)


class Fetcher:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._session: aiohttp.ClientSession | None = None
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._host_last: dict[str, float] = {}
        self._robots: dict[str, tuple[float, Protego]] = {}

    async def __aenter__(self) -> Fetcher:
        connector = aiohttp.TCPConnector(
            limit=10,
            # Mit Proxy geht jede Verbindung zum Proxy; dann greift nur _check_target.
            socket_factory=None if self.settings.outbound_proxy else self._guarded_socket,
        )
        self._session = aiohttp.ClientSession(
            connector=connector,
            timeout=TIMEOUT,
            headers={"User-Agent": self.settings.user_agent},
            cookie_jar=aiohttp.DummyCookieJar(),
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._session:
            await self._session.close()

    # --- SSRF-Schutz -----------------------------------------------------------------------

    def _address_allowed(self, raw: str) -> bool:
        ip = ipaddress.ip_address(raw.split("%")[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if any(ip in net for net in self.settings.allowed_private_nets):
            return True
        if any(ip in net for net in EMBEDDING_NETS):
            return False
        return ip.is_global and not ip.is_multicast

    def _guarded_socket(self, addr_info: tuple) -> socket.socket:
        """Letzte Prüfung auf der Adresse, mit der wirklich verbunden wird.

        Damit helfen weder Weiterleitungen noch wechselnde DNS-Antworten (DNS-Rebinding).
        """
        family, kind, proto, _, sockaddr = addr_info
        if not self._address_allowed(sockaddr[0]):
            raise BlockedAddress(errno.EACCES, "interne Adresse")
        sock = socket.socket(family, kind, proto)
        sock.setblocking(False)
        return sock

    async def _check_target(self, url: str) -> str:
        """Frühe Prüfung mit verständlicher Meldung. Gibt den Host zurück."""
        _, host, port = split_url(url)
        if port not in ALLOWED_PORTS:
            raise FetchError(f"Port {port} ist nicht erlaubt.")
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            )
        except OSError as e:
            if self.settings.outbound_proxy:
                # Hinter einem Proxy löst oft nur dieser Namen auf. Namen ohne Punkt sind intern.
                if "." not in host or host.endswith((".local", ".internal", ".localhost")):
                    raise FetchError(f"Interne Adressen sind nicht erlaubt: {host}") from e
                return host
            raise FetchError(f"Der Name {host} lässt sich nicht auflösen.") from e
        if not all(self._address_allowed(str(i[4][0])) for i in infos):
            raise FetchError(f"Interne Adressen sind nicht erlaubt: {host}")
        return host

    # --- Abruf -----------------------------------------------------------------------------

    async def _once(self, url: str, headers: Mapping[str, str], delay: float) -> Response:
        """Genau eine Anfrage, ohne Weiterleitung."""
        if self._session is None:
            raise RuntimeError("Fetcher ist nicht gestartet")
        host = await self._check_target(url)
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            wait = self._host_last.get(host, 0) + delay - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                async with self._session.get(
                    url,
                    headers=headers,
                    allow_redirects=False,
                    proxy=self.settings.outbound_proxy,
                ) as r:
                    body = bytearray()
                    async for chunk in r.content.iter_chunked(65536):
                        body += chunk
                        if len(body) > MAX_BYTES:
                            raise FetchError("Die Antwort ist größer als 5 MB.")
                    return Response(
                        r.status, url, bytes(body), {k.lower(): v for k, v in r.headers.items()}
                    )
            except TimeoutError as e:
                raise ConnectionFailed("Zeitüberschreitung beim Abruf.") from e
            except (aiohttp.ClientError, OSError, ValueError) as e:
                raise ConnectionFailed(f"Verbindung fehlgeschlagen: {type(e).__name__}: {e}") from e
            finally:
                self._host_last[host] = time.monotonic()

    async def _follow(
        self, url: str, headers: Mapping[str, str], delay: float, robots: bool
    ) -> Response:
        for _ in range(MAX_REDIRECTS + 1):
            wait = delay
            if robots:
                wait = max(delay, await self._robots_delay(url))
            r = await self._once(url, headers, wait)
            if r.status not in (301, 302, 303, 307, 308):
                return r
            url = urljoin(url, r.headers.get("location", ""))
        raise FetchError("Zu viele Weiterleitungen.")

    async def _robots_delay(self, url: str) -> float:
        """Wirft FetchError, wenn robots.txt den Abruf verbietet; sonst das Crawl-Delay."""
        parts = urlsplit(url)
        split_url(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        cached = self._robots.get(origin)
        if cached is None or cached[0] < time.monotonic():
            r = await self._follow(
                origin + "/robots.txt", {}, self.settings.host_delay, robots=False
            )
            if r.status >= 500 or r.status == 429:
                # RFC 9309: Bei Serverfehlern gilt vorsichtshalber alles als gesperrt.
                raise FetchError(
                    f"robots.txt ist gerade nicht abrufbar (HTTP {r.status}).",
                    _retry_after(r.headers.get("retry-after")),
                )
            text = r.body.decode("utf-8", "replace") if r.status == 200 else ""
            if len(self._robots) > 1000:
                self._robots.clear()
            cached = (time.monotonic() + ROBOTS_TTL, Protego.parse(text))
            self._robots[origin] = cached
        agent = self.settings.user_agent
        if not cached[1].can_fetch(url, agent):
            raise FetchError("Die robots.txt dieser Seite verbietet automatische Abrufe.")
        return min(float(cached[1].crawl_delay(agent) or 0), 30.0)

    async def get(
        self,
        url: str,
        headers: Mapping[str, str] | None = None,
        *,
        delay: float | None = None,
        robots: bool = True,
    ) -> Response:
        r = await self._follow(
            url, headers or {}, self.settings.host_delay if delay is None else delay, robots
        )
        if r.status not in (200, 304):
            raise FetchError(
                "Der Server lehnt gerade weitere Anfragen ab (HTTP 429)."
                if r.status == 429
                else f"Der Server antwortet mit HTTP {r.status}.",
                _retry_after(r.headers.get("retry-after")),
            )
        return r
