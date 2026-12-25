"""Suchausdrücke.

Jede Zeile ist eine Alternative (ODER). Innerhalb einer Zeile verbindet " + " Teile, die alle
vorkommen müssen (UND). Gesucht werden ganze Wörter ohne Rücksicht auf Groß-/Kleinschreibung;
"*" steht für beliebige Wortteile, z. B. "Geotextil*".
"""

import re
import unicodedata
from dataclasses import dataclass

MAX_LINES = 50
MAX_LINE_LENGTH = 200
MAX_WILDCARDS = 3


class TermError(ValueError):
    pass


def normalize(text: str) -> str:
    # Weiche Trennzeichen (&shy;) stehen auf Webseiten mitten im Wort.
    return unicodedata.normalize("NFKC", text).replace("\u00ad", "")


def _pattern(phrase: str) -> re.Pattern[str]:
    phrase = re.sub(r"\*+", "*", phrase)
    if not re.search(r"\w", phrase):
        raise TermError(f"„{phrase}“ enthält kein Wort.")
    if phrase.count("*") > MAX_WILDCARDS:
        raise TermError(f"Höchstens {MAX_WILDCARDS} Sternchen je Begriff: „{phrase}“")
    out = []
    for token in re.split(r"(\*|\s+|ß|ẞ|ss)", phrase, flags=re.IGNORECASE):
        if token == "*":  # noqa: S105
            out.append(r"\w{0,60}")
        elif token.isspace():
            out.append(r"\s+")
        elif token.casefold() == "ss":
            out.append("(?:ss|ß)")
        else:
            out.append(re.escape(token))
    return re.compile(r"(?<!\w)" + "".join(out) + r"(?!\w)", re.IGNORECASE)


@dataclass(frozen=True)
class Expression:
    lines: tuple[tuple[str, ...], ...]
    patterns: tuple[tuple[re.Pattern[str], ...], ...]

    def search(self, text: str) -> re.Match[str] | None:
        """Erster Fund der ersten zutreffenden Zeile. Erwartet normalisierten Text."""
        for group in self.patterns:
            found = [p.search(text) for p in group]
            if all(found):
                return found[0]
        return None


def parse(text: str) -> Expression:
    lines = []
    for raw in text.splitlines():
        line = " ".join(normalize(raw).split())
        if not line:
            continue
        if len(line) > MAX_LINE_LENGTH:
            raise TermError(f"Eine Zeile darf höchstens {MAX_LINE_LENGTH} Zeichen haben.")
        parts = tuple(p.strip() for p in line.split(" + "))
        lines.append(parts)
    if len(lines) > MAX_LINES:
        raise TermError(f"Höchstens {MAX_LINES} Zeilen.")
    patterns = tuple(tuple(_pattern(p) for p in parts) for parts in lines)
    return Expression(tuple(lines), patterns)


def snippet(text: str, match: re.Match[str] | None, width: int = 280) -> str:
    if match is None:
        start = 0
    else:
        start = max(0, match.start() - width // 3)
    end = min(len(text), start + width)
    cut = " ".join(text[start:end].split())
    return ("… " if start else "") + cut + (" …" if end < len(text) else "")
