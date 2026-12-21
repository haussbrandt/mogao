"""Build the browser index read by openDictionary in static/dictionary.js."""

import json
import struct
from itertools import accumulate

from core.characters import comparison_key, normalize_word_keys


def _json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def _uint32(values: list[int]) -> bytes:
    return struct.pack(f"<{len(values)}I", *values)


def pack_dictionary(entries: dict) -> bytes:
    """MGO1: little-endian uint32 tables, UTF-16 suffixes, UTF-8 JSON senses."""
    entries = normalize_word_keys(entries)
    # Keep source order for aliases. Only these and long words need indexing
    # at load time (MAX_WORD_LEN in segmenter.js counts code points).
    special = []
    max_length = 0
    for word in entries:
        key = comparison_key(word)
        max_length = max(max_length, len(key.encode("utf-16-le")) // 2)
        if key != word or len(key) > 8:
            special.append(word)
    metadata = _json({"special": special, "maxLength": max_length})

    counts = [0] * 65536
    word_lengths = [0]
    ranks = []
    sense_lengths = [0]
    suffixes = bytearray()
    senses = bytearray()
    # Big-endian sort keys give JS string order even for surrogate pairs.
    for word in sorted(entries, key=lambda w: w.encode("utf-16-be")):
        if not word:
            raise ValueError("Empty dictionary headword")
        encoded = word.encode("utf-16-le")
        counts[int.from_bytes(encoded[:2], "little")] += 1
        suffixes.extend(encoded[2:])
        word_lengths.append(len(encoded) // 2 - 1)
        entry = entries[word]
        ranks.append(entry["f"] or 0)  # Ranks start at 1. Zero means unranked.
        definitions = _json(entry["e"])
        senses.extend(definitions)
        sense_lengths.append(len(definitions))

    # Lengths compress better than absolute offsets. The reader sums them
    # in place. Padding keeps the start of the tables four-byte aligned.
    return b"".join(
        [
            struct.pack(
                "<4sIII", b"MGO1", len(metadata), len(entries), len(suffixes) // 2
            ),
            metadata,
            bytes(-len(metadata) % 4),
            _uint32(list(accumulate(counts, initial=0))),
            _uint32(word_lengths),
            _uint32(ranks),
            _uint32(sense_lengths),
            suffixes,
            senses,
        ]
    )
