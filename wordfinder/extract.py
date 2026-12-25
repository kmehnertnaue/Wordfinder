"""Macht aus Feeds, Webseiten und GDELT-Antworten einheitliche Einträge."""

import calendar
import io
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import feedparser
import lxml.etree
import lxml.html

from .matching import Expression, normalize
from .net import FetchError, Response

MAX_ENTRIES = 1000
MAX_SUMMARY = 20_000
MAX_PAGE = 200_000
BLOCK_TAGS = frozenset(
    "address article aside blockquote br button caption dd div dl dt fieldset figcaption figure "
    "footer form h1 h2 h3 h4 h5 h6 header hr legend li main nav ol option p pre section select "
    "summary table tbody td tfoot th thead tr ul".split()
)
SKIP_TAGS = ("script", "style", "noscript", "template", "svg", "head", "iframe")
# Die bekanntere DOC-API (doc/doc) durchsucht nur englische Übersetzungen: Deutsche Wörter liefern
# dort ohne Fehlermeldung nichts. Die Context-API sucht in der Originalsprache, satzweise.
GDELT_API = "https://api.gdeltproject.org/api/v2/context/context?"
TRACKING = re.compile(r"^(utm_\w+|fbclid|gclid|dclid|msclkid|mc_[ce]id|wt_mc|at_medium)$", re.I)


class UnsearchableTerms(ValueError):
    pass


@dataclass(frozen=True)
class Entry:
    key: str
    url: str
    title: str
    summary: str = ""
    published: int | None = None


def canonical_url(url: str) -> str:
    """Vergleichsform einer Adresse, damit Tracking-Parameter keine Dubletten erzeugen."""
    parts = urlsplit(url)
    query = urlencode(
        [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not TRACKING.match(k)]
    )
    return urlunsplit(
        ("https", parts.netloc.lower(), parts.path.rstrip("/"), query, parts.fragment)
    )


def title_key(title: str) -> str:
    return " ".join(re.findall(r"\w+", normalize(title).casefold()))


def _lines(text: str) -> list[str]:
    return [line for raw in text.splitlines() if (line := " ".join(raw.split()))]


def _node_text(node: lxml.html.HtmlElement) -> str:
    out: list[str] = []
    for event, el in lxml.etree.iterwalk(node, events=("start", "end")):
        block = el.tag in BLOCK_TAGS
        if event == "start":
            if block:
                out.append("\n")
            if isinstance(el.tag, str):
                out.append(re.sub(r"\s+", " ", el.text or ""))
        else:
            if block:
                out.append("\n")
            if el is not node:
                out.append(re.sub(r"\s+", " ", el.tail or ""))
    return normalize("".join(out))


def _parse_html(body: bytes | str, charset: str | None = None) -> lxml.html.HtmlElement | None:
    if isinstance(body, str):
        body, charset = body.encode("utf-8", "replace"), "utf-8"
    if not body.strip():
        return None
    if charset is None:
        # Ohne Angabe im Header entscheidet <meta charset>; fehlt auch das, ist es UTF-8 oder alt.
        if not re.search(rb"<meta[^>]+charset", body[:4096], re.I):
            try:
                body.decode("utf-8")
                charset = "utf-8"
            except UnicodeDecodeError:
                charset = "cp1252"
    try:
        parser = lxml.html.HTMLParser(encoding=charset, remove_comments=True, remove_pis=True)
    except LookupError:
        parser = lxml.html.HTMLParser(encoding="utf-8", remove_comments=True, remove_pis=True)
    try:
        root = lxml.html.document_fromstring(body, parser=parser)
    except lxml.etree.ParserError, ValueError:
        return None
    lxml.etree.strip_elements(root, *SKIP_TAGS, with_tail=False)
    return root


def html_to_text(html: str) -> str:
    root = _parse_html(html)
    return "\n".join(_lines(_node_text(root))) if root is not None else ""


def page_lines(response: Response, selector: str, ignore: Expression) -> list[str]:
    root = _parse_html(response.body, response.charset)
    nodes: list[lxml.html.HtmlElement] = []
    if root is not None:
        nodes = root.cssselect(selector) if selector else [root]
    if selector and not nodes:
        raise FetchError(f"Der CSS-Selektor „{selector}“ findet nichts auf der Seite.")
    lines = [line for n in nodes for line in _lines(_node_text(n)) if not ignore.search(line)]
    if not lines:
        raise FetchError("Die Seite enthält keinen lesbaren Text (evtl. nur per JavaScript).")
    return lines


def page_diff(old: Iterable[str], new: Iterable[str]) -> tuple[list[str], list[str]]:
    """Hinzugekommene und entfallene Zeilen; reines Umsortieren zählt nicht."""
    old, new = list(dict.fromkeys(old)), list(dict.fromkeys(new))
    old_set, new_set = set(old), set(new)
    return [x for x in new if x not in old_set], [x for x in old if x not in new_set]


def parse_feed(response: Response) -> list[Entry]:
    # BytesIO ist wichtig: Reine Bytes deutet feedparser notfalls als lokalen Dateipfad.
    feed = feedparser.parse(
        io.BytesIO(response.body),
        response_headers={"content-type": response.headers.get("content-type", "")},
    )
    if not feed.get("version") and not feed.entries:
        raise FetchError("Unter der Adresse liegt kein RSS- oder Atom-Feed.")
    links = [e.get("link", "") for e in feed.entries]
    entries = []
    for e, raw_link in zip(feed.entries[:MAX_ENTRIES], links, strict=False):
        link = urljoin(response.url, raw_link)
        if urlsplit(link).scheme not in ("http", "https"):
            link = response.url
        title = html_to_text(e.get("title", "")).replace("\n", " ")
        parts = [e.get("summary", "")] + [c.get("value", "") for c in e.get("content", [])]
        summary = "\n".join(dict.fromkeys(t for p in parts if (t := html_to_text(p))))
        stamp = e.get("published_parsed") or e.get("updated_parsed")
        key = canonical_url(link)
        if not raw_link or links.count(raw_link) > 1:
            # Manche Feeds verlinken alle Einträge auf dieselbe Seite.
            key += "|" + (e.get("id") or title)
        entries.append(
            Entry(
                key,
                link,
                title or summary[:120] or link,
                summary[:MAX_SUMMARY],
                calendar.timegm(stamp) if stamp else None,
            )
        )
    return entries


# --- Suchanfragen ------------------------------------------------------------------------------


def _query_atom(atom: str) -> str | None:
    """Suchdienste kennen kein "*"; am Ende lässt es sich weglassen, sonst entfällt die Zeile."""
    atom = atom.rstrip("*").replace('"', " ").strip()
    return atom if atom and "*" not in atom else None


def _query_lines(expression: Expression) -> list[list[str]]:
    groups = [[_query_atom(a) for a in line] for line in expression.lines]
    usable = [[a for a in g if a] for g in groups if all(g)]
    if not usable:
        raise UnsearchableTerms(
            "Für Suchdienste muss mindestens eine Zeile ohne Sternchen am Anfang oder in der "
            "Mitte auskommen."
        )
    return usable


def gdelt_urls(expression: Expression, language: str) -> list[str]:
    singles, queries, block = [], [], ""
    for line in _query_lines(expression):
        quoted = [f'"{a}"' for a in line]
        if len(quoted) > 1:
            queries.append(" ".join(quoted))
        else:
            singles.append(quoted[0])
    for s in singles:
        if block and len(block) + len(s) > 180:
            queries.append(block)
            block = ""
        block += (" OR " if block else "") + s
    if block:
        queries.append(block)
    urls = []
    for q in queries:
        if " OR " in q:
            q = f"({q})"
        params = {
            "query": q,
            "mode": "artlist",
            "format": "json",
            "timespan": "72h",  # mehr bietet die Schnittstelle nicht
            "maxrecords": "200",
            "sort": "datedesc",
            "searchlang": language,
        }
        urls.append(GDELT_API + urlencode(params))
    return urls


def search_feed_urls(template: str, expression: Expression) -> list[str]:
    return [
        template.replace("{query}", quote(" ".join(f'"{a}"' if " " in a else a for a in line), ""))
        for line in _query_lines(expression)
    ]


def parse_gdelt(response: Response) -> list[Entry]:
    text = response.body.decode("utf-8", "replace").strip()
    if not text:
        return []
    try:
        articles = json.loads(text, strict=False).get("articles", [])
    except (ValueError, AttributeError) as e:
        # Fehler meldet GDELT als Klartext mit Status 200.
        raise FetchError(f"GDELT meldet: {text[:200]}") from e
    entries = []
    for a in articles:
        url = str(a.get("url", ""))
        if urlsplit(url).scheme not in ("http", "https"):
            continue
        try:
            stamp = datetime.strptime(a.get("seendate", ""), "%Y%m%dT%H%M%SZ")
            published = int(stamp.replace(tzinfo=UTC).timestamp())
        except ValueError:
            published = None
        title = " ".join(str(a.get("title", "")).split()) or url
        summary = f"{a.get('context') or a.get('sentence') or ''} ({a.get('domain', '')})".strip()
        entries.append(Entry(canonical_url(url), url, title, summary, published))
    return entries
