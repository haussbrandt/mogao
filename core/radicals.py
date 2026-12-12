"""One-to-one radical substitutions for word matching, never for display."""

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
