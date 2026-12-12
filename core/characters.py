"""Chinese character counting and radical normalization for word matching."""

import json
import re
from pathlib import Path

# Unicode 17 EquivalentUnifiedIdeograph.txt, radical blocks only. The browser
# includes the same table in its templates. No general compatibility folding.
_TABLE = str.maketrans(
    json.loads(
        (Path(__file__).resolve().parents[1] / "templates" / "radicals.json").read_text(
            encoding="utf-8"
        )
    )
)
_RADICAL = re.compile(r"[\u2e80-\u2fd5]")


def normalize_radicals(text: str) -> str:
    """Substitute radicals one-to-one for matching, never for display."""
    return text.translate(_TABLE) if _RADICAL.search(text) else text


def normalize_word_keys(words: dict) -> dict:
    """Prefer an existing ordinary spelling when both keys are present."""
    result = {}
    for key, value in words.items():
        word = normalize_radicals(key)
        if word not in result or (
            value is not None and (key == word or result[word] is None)
        ):
            result[word] = value
    return result


# Unicode 17 Script=Han, including characters newer than Python's unicodedata.
CHINESE_RE = re.compile(
    r"[\u2e80-\u2e99\u2e9b-\u2ef3\u2f00-\u2fd5\u3005\u3007\u3021-\u3029\u3038-\u303b"
    r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufa6d\ufa70-\ufad9"
    r"\U00016fe2-\U00016fe3\U00016ff0-\U00016ff6\U00020000-\U0002a6df"
    r"\U0002a700-\U0002b81d\U0002b820-\U0002cead\U0002ceb0-\U0002ebe0"
    r"\U0002ebf0-\U0002ee5d\U0002f800-\U0002fa1d\U00030000-\U0003134a"
    r"\U00031350-\U00033479]"
)


def count_chinese_characters(text: str) -> int:
    return sum(1 for _ in CHINESE_RE.finditer(text))
