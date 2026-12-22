"""Language hints for display only. Never change the spelling used for lookup."""

import re
from collections import Counter
from collections.abc import Iterable
from functools import cache

from core.characters import CHINESE_RE
from core.paths import Script


def chinese_tag(tag: str | None) -> str | None:
    tag = (tag or "").strip().replace("_", "-")
    if re.fullmatch(r"zh(?:-[A-Za-z0-9]{2,8})*", tag, re.IGNORECASE):
        return tag
    return None


SIMPLIFIED_SUBTAGS = ("hans", "cn", "sg", "my")
TRADITIONAL_SUBTAGS = ("hant", "tw", "hk", "mo")


def script_hint(tag: str) -> tuple[Script | None, int]:
    parts = tag.lower().replace("_", "-").split("-")
    for part in parts[1:]:
        if part in ("hans", "hant"):
            return ("simplified" if part == "hans" else "traditional"), 2
    for part in parts[1:]:
        if part in SIMPLIFIED_SUBTAGS[1:]:
            return "simplified", 1
        if part in TRADITIONAL_SUBTAGS[1:]:
            return "traditional", 1
    return None, 0


def script_sublangs(script: Script) -> str:
    """yt-dlp --sub-langs pattern matching one Chinese script."""
    if script == "traditional":
        hints, exclude = TRADITIONAL_SUBTAGS, "hans"
    else:
        hints, exclude = SIMPLIFIED_SUBTAGS, "hant"
    return rf"zh.*[-_](?:{'|'.join(hints)})(?:[-_].*)?,-zh.*[-_]{exclude}(?:[-_].*)?"


def first_script_tag(tags: Iterable[str | None]) -> str | None:
    """A generic zh must not mask a more specific tag or the book default."""
    for value in tags:
        tag = chinese_tag(value)
        if tag and script_hint(tag)[0]:
            return tag
    return None


@cache
def _indicators() -> dict[str, int]:
    """Only count characters for which every dictionary sense agrees."""
    # Reuse the coverage cache without importing the job pipeline in the EPUB parser.
    from core import coverage

    signature = coverage.file_signature(coverage.BASE_DICTIONARY)
    if not signature:
        return {}
    dictionary = coverage.load_base_dictionary(tuple(signature))
    indicators = {}
    for char, word in dictionary.items():
        if len(char) != 1 or not word.get("e"):
            continue
        if all(entry.get("t") for entry in word["e"]):
            indicators[char] = 1
        elif all(entry.get("s") for entry in word["e"]):
            indicators[char] = -1
    return indicators


def title_language(title: str, fallback: str = "zh") -> str | None:
    """Let titles without Han characters inherit the page language."""
    if not CHINESE_RE.search(title):
        return None
    return display_language(Counter(title), fallback)


def display_language(
    counts: Counter[str], fallback: str = "zh", *, min_balance: int = 1
) -> str:
    indicators = _indicators()
    balance = sum(count * indicators.get(char, 0) for char, count in counts.items())
    if abs(balance) < min_balance:
        return fallback
    script = "simplified" if balance > 0 else "traditional"
    if script_hint(fallback)[0] == script:
        return fallback
    return "zh-Hans" if balance > 0 else "zh-Hant"
