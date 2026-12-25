import time

import pytest

from wordfinder.matching import TermError, normalize, parse, snippet


@pytest.mark.parametrize(
    ("terms", "text", "expected"),
    [
        ("Geotextil", "Neues GEOTEXTIL vorgestellt", True),
        ("Geotextil", "Neue Geotextilien vorgestellt", False),
        ("Geotextil*", "Neue Geotextilien vorgestellt", True),
        ("*abdichtung", "Die Deponieabdichtung hält", True),
        ("Deponie + Abdichtung", "Abdichtung einer Deponie", True),
        ("Deponie + Abdichtung", "Eine Deponie", False),
        ("Deponie\nTunnel", "Ein Tunnel", True),
        ("C++", "Wir nutzen C++ täglich", True),
        ("Straße", "STRASSE gesperrt", True),
        ("Strasse", "Die Straße", True),
        ("Kreis lauf", "Kreis\n  lauf", True),
        ("Geotextil", normalize("Geo\u00adtextil"), True),
        ("", "irgendwas", False),
        ("A.B", "AxB", False),
    ],
)
def test_search(terms, text, expected):
    assert bool(parse(terms).search(text)) is expected


@pytest.mark.parametrize("bad", ["*", "a + *", "a*b*c*d*e", "x" * 201, "a\n" * 51, "+ + a"])
def test_invalid(bad):
    with pytest.raises(TermError):
        parse(bad)


def test_wildcards_stay_fast_on_hostile_text():
    start = time.perf_counter()
    parse("a*a*a*b").search("a" * 200_000)
    assert time.perf_counter() - start < 10


def test_snippet_centres_on_match():
    text = "x " * 500 + "Geotextil" + " y" * 500
    cut = snippet(text, parse("Geotextil").search(text))
    assert "Geotextil" in cut and cut.startswith("… ") and len(cut) < 300
