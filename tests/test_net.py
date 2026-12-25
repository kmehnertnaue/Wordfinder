import dataclasses
import socket

import pytest

from wordfinder.net import Fetcher, FetchError, split_url


def fetch(run, settings, url, **kw):
    async def go():
        async with Fetcher(settings) as f:
            return await f.get(url, **kw)

    return run(go())


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1", "10.1.2.3", "192.168.1.1", "172.17.0.1", "169.254.169.254", "0.0.0.0",
        "100.64.0.1", "224.0.0.1", "::1", "fe80::1%eth0", "fd00::1", "::ffff:127.0.0.1",
        "::ffff:10.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::",
    ],
)  # fmt: skip
def test_internal_addresses_blocked(settings, ip):
    f = Fetcher(dataclasses.replace(settings, allowed_private_nets=()))
    assert not f._address_allowed(ip)


def test_public_addresses_allowed(settings):
    f = Fetcher(settings)
    assert f._address_allowed("1.1.1.1") and f._address_allowed("2606:4700:4700::1111")


@pytest.mark.parametrize(
    "url", ["file:///etc/passwd", "ftp://a.de", "http://", "http://u:p@a.de/", "http://a:99999/"]
)
def test_bad_urls(url):
    with pytest.raises(FetchError):
        split_url(url)


def test_localhost_and_odd_spellings_blocked(run, settings, site):
    strict = dataclasses.replace(settings, allowed_private_nets=())
    port = site.server.server_port
    for host in ("127.0.0.1", "localhost", "2130706433", "0x7f.1", "[::ffff:127.0.0.1]"):
        with pytest.raises(FetchError, match=r"Interne|auflösen"):
            fetch(run, strict, f"http://{host}:{port}/")
    assert site.requests == []


def test_dns_rebinding_blocked_at_connect(run, settings, site, monkeypatch):
    """Die Vorprüfung sieht eine öffentliche Adresse, die Verbindung ginge nach innen."""
    strict = dataclasses.replace(settings, allowed_private_nets=())

    async def fooled(self, url):
        return "127.0.0.1"

    monkeypatch.setattr(Fetcher, "_check_target", fooled)
    with pytest.raises(FetchError, match="interne Adresse"):
        fetch(run, strict, site.url + "/", robots=False)
    assert site.requests == []


def test_redirect_to_internal_blocked(run, settings, site):
    site.routes["/"] = (302, {"Location": "http://169.254.169.254:80/latest"}, b"")
    with pytest.raises(FetchError, match="Interne"):
        fetch(run, settings, site.url + "/")
    site.routes["/"] = (302, {"Location": "file:///etc/passwd"}, b"")
    with pytest.raises(FetchError, match="http"):
        fetch(run, settings, site.url + "/")


def test_redirect_loop_and_success(run, settings, site):
    site.routes["/loop"] = (301, {"Location": "/loop"}, b"")
    with pytest.raises(FetchError, match="Weiterleitungen"):
        fetch(run, settings, site.url + "/loop")
    site.routes["/a"] = (301, {"Location": "/b"}, b"")
    site.routes["/b"] = (200, {}, b"da")
    r = fetch(run, settings, site.url + "/a")
    assert (r.body, r.url) == (b"da", site.url + "/b")


def test_robots(run, settings, site):
    site.routes["/robots.txt"] = (200, {}, b"User-agent: *\nDisallow: /geheim*\n")
    site.routes["/ok"] = site.routes["/geheim1"] = (200, {}, b"x")
    assert fetch(run, settings, site.url + "/ok").status == 200
    with pytest.raises(FetchError, match="robots"):
        fetch(run, settings, site.url + "/geheim1")
    assert "/geheim1" not in [p for p, _ in site.requests]
    site.routes["/robots.txt"] = (503, {"Retry-After": "120"}, b"")
    with pytest.raises(FetchError, match="robots") as e:
        fetch(run, settings, site.url + "/ok")
    assert e.value.retry_after == 120


def test_size_limit_applies_after_decompression(run, settings, site):
    import gzip

    site.routes["/bomb"] = (200, {"Content-Encoding": "gzip"}, gzip.compress(bytes(50_000_000)))
    with pytest.raises(FetchError, match="5 MB"):
        fetch(run, settings, site.url + "/bomb")


def test_connection_errors_are_readable(run, settings, monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr("wordfinder.net.ALLOWED_PORTS", {port})
    with pytest.raises(FetchError, match="Verbindung fehlgeschlagen"):
        fetch(run, settings, f"http://127.0.0.1:{port}/")
