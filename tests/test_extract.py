from urllib.parse import parse_qs, urlsplit

import pytest

from wordfinder import extract
from wordfinder.matching import parse
from wordfinder.net import FetchError, Response

NONE = parse("")


def page(html, selector="", ignore="", ctype="text/html; charset=utf-8"):
    body = html if isinstance(html, bytes) else html.encode()
    r = Response(200, "https://e.org/", body, {"content-type": ctype})
    return extract.page_lines(r, selector, parse(ignore))


def feed(xml, ctype="application/rss+xml"):
    body = xml if isinstance(xml, bytes) else xml.encode()
    return extract.parse_feed(Response(200, "https://e.org/f/", body, {"content-type": ctype}))


def test_inline_tags_do_not_split_phrases_and_scripts_vanish():
    html = "<title>T</title><p>Neue <b>Geo</b>textil Bahn</p><script>x=1</script><div>B</div>rest"
    assert page(html) == ["Neue Geotextil Bahn", "B", "rest"]


def test_selector_and_ignore():
    html = "<nav>Menü</nav><main><p>Text</p><p>Stand: 12:01</p></main>"
    assert page(html, "main", "Stand:") == ["Text"]
    with pytest.raises(FetchError, match="Selektor"):
        page(html, "#fehlt")


@pytest.mark.parametrize("html", ["", "<script>app()</script>", "<!-- x -->"])
def test_empty_page_is_an_error_not_a_change(html):
    with pytest.raises(FetchError, match="keinen lesbaren Text"):
        page(html)


@pytest.mark.parametrize(
    ("body", "ctype"),
    [
        ("<p>Böschung</p>".encode("latin-1"), "text/html"),
        ("<p>Böschung</p>".encode("latin-1"), "text/html; charset=iso-8859-1"),
        ('<meta charset="iso-8859-1"><p>Böschung</p>'.encode("latin-1"), "text/html"),
        ("<p>Böschung</p>".encode(), "text/html"),
        ("<p>Böschung</p>".encode(), "text/html; charset=gibtsnicht"),
    ],
)
def test_charsets(body, ctype):
    assert page(body, ctype=ctype) == ["Böschung"]


def test_diff_ignores_reordering():
    assert extract.page_diff(["a", "b"], ["b", "a"]) == ([], [])
    assert extract.page_diff(["a", "b"], ["b", "c"]) == (["c"], ["a"])


def test_rss():
    items = feed(
        """<rss version="2.0"><channel><title>x</title>
        <item><title>A &amp;amp; B</title><link>/a?utm_source=rss&amp;id=1</link>
        <description>&lt;p&gt;Hallo &lt;b&gt;Welt&lt;/b&gt;&lt;/p&gt;</description>
        <pubDate>Mon, 21 Dec 2026 10:00:00 +0100</pubDate></item>
        <item><title>Böse</title><link>javascript:alert(1)</link></item></channel></rss>"""
    )
    assert (items[0].title, items[0].summary) == ("A & B", "Hallo Welt")
    assert items[0].url == "https://e.org/a?utm_source=rss&id=1"
    assert items[0].key == "https://e.org/a?id=1"
    assert items[0].published == 1797843600
    assert items[1].url.startswith("https://e.org/")


def test_feed_entries_sharing_one_link_stay_separate():
    item = "<item><title>{0}</title><link>https://e.org/s</link><guid>{0}</guid></item>"
    xml = f'<rss version="2.0"><channel>{item.format("a")}{item.format("b")}</channel></rss>'
    assert len({e.key for e in feed(xml)}) == 2


def test_feed_body_is_never_treated_as_path_and_html_is_rejected():
    for body in (b"/etc/passwd", b"<html><body>Hallo</body></html>", b""):
        with pytest.raises(FetchError, match="kein RSS"):
            feed(body)


def queries(urls):
    return [parse_qs(urlsplit(u).query)["query"][0] for u in urls]


def test_gdelt_queries():
    urls = extract.gdelt_urls(parse("Geotextil*\nBodenschutz\nDeponie + neue Halde"), "german")
    assert queries(urls) == [
        '"Deponie" "neue Halde"',
        '("Geotextil" OR "Bodenschutz")',
    ]
    assert all("/context/context?" in u and "searchlang=german" in u for u in urls)
    many = extract.gdelt_urls(parse("\n".join(f"Begriff{i}" for i in range(50))), "german")
    assert len(many) > 1 and all(len(q) < 250 for q in queries(many))


def test_leading_wildcard_cannot_be_searched():
    with pytest.raises(extract.UnsearchableTerms):
        extract.gdelt_urls(parse("*abdichtung"), "german")
    assert len(extract.gdelt_urls(parse("*abdichtung\nDeponie"), "german")) == 1


def test_search_feed_urls_are_encoded():
    assert extract.search_feed_urls("https://e.org/?q={query}&f=rss", parse("a b + c&d")) == [
        "https://e.org/?q=%22a%20b%22%20c%26d&f=rss"
    ]


def test_parse_gdelt():
    def r(body):
        return extract.parse_gdelt(Response(200, "https://g/", body.encode()))

    ok = r(
        '{"articles":[{"url":"https://a.de/x","title":"T  x","domain":"a.de",'
        '"context":"Satz mit Deponie.",'
        '"seendate":"20261225T101500Z"},{"url":"javascript:1","title":"b"}]}'
    )
    assert [(e.title, e.summary, e.published) for e in ok] == [
        ("T x", "Satz mit Deponie. (a.de)", 1798193700)
    ]
    assert r("") == [] and r("{}") == []
    with pytest.raises(FetchError, match="too short"):
        r("Your query was too short.")
