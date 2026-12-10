"""Keyword matching tuned for Vietnamese text, where posts are often typed without diacritics.

A keyword written without diacritics ("gia re") is matched accent-insensitively, so it also
hits "giá rẻ". A keyword written with diacritics ("bán") matches that exact spelling or the
fully unaccented form ("ban"), but not a different accented word ("bạn").
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

REGEX_PREFIX = "re:"


def strip_accents(text: str) -> str:
    text = text.replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def _word_pattern(phrase: str) -> re.Pattern[str]:
    body = r"\s+".join(re.escape(part) for part in phrase.split())
    return re.compile(rf"(?<!\w){body}(?!\w)")


@dataclass(frozen=True)
class _Rule:
    label: str
    on_folded: tuple[re.Pattern[str], ...] = ()
    on_stripped: tuple[re.Pattern[str], ...] = ()

    def hit(self, folded: str, stripped: str) -> bool:
        return any(p.search(folded) for p in self.on_folded) or any(
            p.search(stripped) for p in self.on_stripped
        )


def _compile(keyword: str) -> _Rule:
    if keyword.startswith(REGEX_PREFIX):
        return _Rule(keyword, on_folded=(re.compile(keyword[len(REGEX_PREFIX):], re.IGNORECASE),))
    folded = fold(keyword).strip()
    plain = strip_accents(folded)
    if plain == folded:
        return _Rule(keyword, on_stripped=(_word_pattern(plain),))
    return _Rule(keyword, on_folded=(_word_pattern(folded), _word_pattern(plain)))


class Matcher:
    def __init__(self, keywords: Iterable[str], exclude: Iterable[str] = ()):
        self._rules = [_compile(k) for k in keywords]
        self._exclude = [_compile(k) for k in exclude]

    def match(self, text: str) -> list[str]:
        """Return the keywords (as written in config) that hit `text`, or [] if excluded."""
        if not text or self.excluded(text):
            return []
        folded = fold(text)
        stripped = strip_accents(folded)
        return [r.label for r in self._rules if r.hit(folded, stripped)]

    def excluded(self, text: str) -> bool:
        folded = fold(text)
        stripped = strip_accents(folded)
        return any(r.hit(folded, stripped) for r in self._exclude)
