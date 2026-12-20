"""Reading chunks, structured dictionary requests and per-field validation."""

import json
import math
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from functools import lru_cache

from core import coverage
from core.characters import (
    CHINESE_RE,
    comparison_key,
    count_chinese_characters,
    matching_spans,
    normalize_radicals,
)
from integrations.llm_client import LLMResponseError

SINGLE_CHUNK_LIMIT = 3000
CHAPTER_BATCH_LIMIT = 2000
MAX_CHAPTERS_PER_REQUEST = 8
MAX_SOURCE_CHARS = 10_000
TARGET_SIZE = 2500
OVERLAP = 200
DEFINITION_BATCH_SIZE = 64
CORRECTION_BATCH_SIZE = 16
CONTEXT_RADIUS = 250


def _split_targets(size: int) -> list[int]:
    """Balance new Han characters across requests before adding overlap."""
    if size <= SINGLE_CHUNK_LIMIT:
        return []
    n = math.ceil(size / TARGET_SIZE)
    return [round(size * i / n) for i in range(1, n)]


def chapter_chunks(text: str) -> list[str]:
    """Balance by Han count. Prefer paragraphs, then sentences, then characters."""
    size = count_chinese_characters(text)
    targets = _split_targets(size)
    if not targets:
        return [text] if size else []

    # Store string offsets by Han count. A single huge paragraph must still split.
    offsets = [0, *(m.end() for m in CHINESE_RE.finditer(text))]
    boundaries = [
        [m.end() for m in re.finditer(pattern, text)]
        for pattern in (r"\n+", r"[。！？…]+[”’」』]*")
    ]
    chunks = []
    start = 0
    for target in targets:
        end = offsets[target]
        for breaks in boundaries:
            pos = bisect_left(breaks, offsets[target])
            nearby = breaks[max(0, pos - 1) : pos + 1]
            if nearby:
                boundary = min(nearby, key=lambda b: abs(b - offsets[target]))
                if offsets[target - 250] <= boundary <= offsets[target + 250]:
                    end = boundary
                    break
        chunks.append(text[start:end])
        # Include the last ~200 characters of the previous chunk as context.
        back = offsets[max(0, bisect_right(offsets, end) - 1 - OVERLAP)]
        paragraph = text.rfind("\n", 0, back) + 1
        start = paragraph if back - paragraph <= 250 else back
    chunks.append(text[start:])
    return chunks


def _bounded_requests(text: str, separator: str = "\n"):
    """Cap source text after Han-based chunking, including any overlap."""
    start = 0
    while len(text) - start > MAX_SOURCE_CHARS:
        end = start + MAX_SOURCE_CHARS
        # Prefer a paragraph or cue break in the latter half of the window.
        boundary = text.rfind(separator, start + MAX_SOURCE_CHARS // 2, end)
        if boundary != -1:
            end = boundary + len(separator)
        if CHINESE_RE.search(text, start, end):
            yield [text[start:end]]
        # Keep context when forced to cut through a long line.
        start = end if boundary != -1 else end - OVERLAP
    if CHINESE_RE.search(text, start):
        yield [text[start:]]


def book_input(spine) -> list[list[str]]:
    """Keep the original excerpts grouped by request for source-specific examples."""
    chunks = []
    pending = []
    count = 0
    for chapter in spine:
        blocks = coverage.html_blocks(chapter.content)
        text = normalize_radicals(
            "\n".join(" ".join(b.split()) for b in blocks if b.strip())
        )
        if not text:
            continue
        size = count_chinese_characters(text)
        if not size:
            continue
        if pending and (
            count + size > CHAPTER_BATCH_LIMIT
            or sum(map(len, pending)) + len(text) > MAX_SOURCE_CHARS
            or len(pending) == MAX_CHAPTERS_PER_REQUEST
        ):
            chunks.append(pending)
            pending = []
            count = 0
        if size > SINGLE_CHUNK_LIMIT or len(text) > MAX_SOURCE_CHARS:
            for part in chapter_chunks(text):
                chunks.extend(_bounded_requests(part))
        else:
            pending.append(text)
            count += size
    if pending:
        chunks.append(pending)
    return chunks


def subtitle_input(subtitles) -> list[list[str]]:
    """Each subtitle request supplies one excerpt, including adjacent dialogue."""
    cues = []
    counts = [0]
    for _, lines in coverage.subtitle_sections(subtitles):
        cue = "\n".join(" ".join(line.split()) for line in lines if line.strip())
        if cue:
            cue = normalize_radicals(cue)
            cues.append(cue)
            counts.append(counts[-1] + count_chinese_characters(cue))

    def nearest(target):
        index = bisect_left(counts, target)
        if index and target - counts[index - 1] < counts[index] - target:
            return index - 1
        return index

    chunks = []
    start = previous = 0
    for target in _split_targets(counts[-1]):
        end = nearest(target)
        # Multiple targets can fall within one unusually long cue.
        if end <= previous or counts[end] == counts[-1]:
            continue
        chunks.extend(_bounded_requests("\n\n".join(cues[start:end]), "\n\n"))
        start = max(previous, nearest(max(0, counts[end] - OVERLAP)))
        previous = end
    if cues:
        chunks.extend(_bounded_requests("\n\n".join(cues[start:]), "\n\n"))
    return chunks


CATEGORIES = (
    "people_and_nicknames",
    "named_places_groups_and_brands",
    "titles_of_works",
    "fictional_terms_and_specialist_vocabulary",
    "idioms_slang_and_regional_expressions",
    "other_useful_vocabulary",
)


def _object(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_STRINGS = {"type": "array", "items": {"type": "string"}}
_CATEGORIES_SCHEMA = _object({category: _STRINGS for category in CATEGORIES})
EXTRACTION_SCHEMA = _object({"words": _CATEGORIES_SCHEMA})
_ENTRY = _object(
    {
        "word": {"type": "string"},
        "traditional": {"type": "string"},
        "simplified": {"type": "string"},
        "pinyin": _STRINGS,
        "english_meaning": {"type": "string"},
    }
)
DEFINITION_SCHEMA = _object({"words": {"type": "array", "items": _ENTRY}})

EXTRACTION_PROMPT = """\
Build a glossary for a Chinese learner. Read the full text, checking the start, middle and end. Include every distinct item even if mentioned only once.
1. People, nicknames, organizations, brands, places, titles of works and other proper names. Include full personal names (keep middle dots) and shorter names used independently. A common word used as a name counts. Preserve each name in a list or roll call.
2. Named objects, groups, creatures, concepts, abilities and other terminology specific to this work. Keep meaningful compound terms intact.
3. Specialized vocabulary, idioms and slang whose meaning an intermediate reader could easily miss.
Prioritize vocabulary that an intermediate Chinese learner would benefit from having explained, including uncommon words, regional expressions, culturally specific concepts and specialized terminology from any subject. Avoid routine, widely understood vocabulary used in its ordinary meaning. Do not exclude vocabulary simply because it belongs to an everyday topic.
Ignore OCR debris, captions that merely label text, bare numbers, chapter headings, translations and ordinary example sentences in other languages. Keep foreign proper names.
Return only exact headwords as written, one per distinct spelling, no title brackets or surrounding punctuation, no translations. Don't append a person's job title to their name. Check for overlooked names before finishing.
List personal names first, checking every paragraph for one-off names. Preserve full names even when also giving shorter variants. Then list places, groups, works, named techniques, invented terms, idioms, slang and specialized vocabulary. Leave irrelevant categories empty.
A personal name qualifies even if it is also a common noun. Slang and regional expressions qualify even in everyday dialogue.
Use idioms_slang_and_regional_expressions for idioms and regional speech. Use other_useful_vocabulary for any valuable learner headword outside the named groups. Never omit an item just because it falls outside a category.
Before finishing, make a separate vocabulary check. Reread each paragraph or stretch of dialogue from beginning to end, including passages dominated by names. Look for overlooked specialist terms, cultural references, idioms, regional expressions and useful compounds, even when mentioned only once or in passing. Add any you missed in the appropriate category. Keep names already found. Skip routine vocabulary and ordinary descriptive phrases.
"""

_DEFINITION_PROMPT = """\
Create a Chinese learner's dictionary. Return one entry per item, in order. Copy word EXACTLY. Use category and examples to identify the meaning IN THIS TEXT. Hints show possible alternative spellings and readings per character. Check them against the meaning. Both spelling fields must contain Chinese spellings for Chinese headwords. Change only the script, never translate, localize, abbreviate or paraphrase.
Output pinyin as an array, exactly one tone-marked syllable per Han character. Use a standalone middle dot element for each middle dot. For Latin-only words keep original spelling and empty pinyin. For personal names capitalize surname and first syllable of given name only. Capitalize the first syllable of other proper names. Mark tones carefully.
For a mixed-script headword use exactly one element per character, preserving non-Han letters and punctuation.
"""
_REMINDER = """\
Final check before answering: read the category and actual usage for each item. When a word serves as a person's name, a place, a business or a brand, define that usage, even if it is also a common word. Distinguish full names, given names, surnames and nicknames. For names give only a neutral name gloss and conventional English equivalent if known. No character roles, relationships, story events or spoilers. Explain specialist vocabulary with one distinguishing feature. Give standalone English definitions under 25 words. Check pinyin and both spellings."""


def extraction_request(chapters):
    if len(chapters) == 1:
        return EXTRACTION_PROMPT + "Text:\n" + chapters[0], EXTRACTION_SCHEMA
    parts = {f"chapter_{i}": text for i, text in enumerate(chapters, 1)}
    prompt = EXTRACTION_PROMPT + (
        "Process each chapter independently. Return a separate set of categories for EVERY chapter, including the last one. "
        "Check each for names mentioned once. Only include terms found in that chapter.\n"
    )
    schema = _object({key: _CATEGORIES_SCHEMA for key in parts})
    return prompt + "\n\n".join(f"{key}\n{text}" for key, text in parts.items()), schema


def extraction_results(data, chapters):
    if len(chapters) == 1:
        return [extract_terms(data, chapters[0])]
    if not isinstance(data, dict):
        raise LLMResponseError("Missing chapter results")
    # Validate every chapter before checkpointing any part of this request.
    return [
        extract_terms({"words": data.get(f"chapter_{i}")}, text)
        for i, text in enumerate(chapters, 1)
    ]


# Keep a single name separator in generated entries, even when the source
# alternates between a middle dot and a spaced bullet across chapters.
_NAME_DOT = re.compile(
    rf"(?<={CHINESE_RE.pattern})[\s\ufeff]*[·•・･][\s\ufeff]*(?={CHINESE_RE.pattern})"
)


def _headword(raw):
    # Tabs may appear in a model reply but cannot be saved as known words.
    word = normalize_radicals(raw.strip().replace("\t", " "))
    if word.splitlines() != [word]:
        return ""
    return _NAME_DOT.sub("·", word)


def extract_terms(data, text):
    groups = data.get("words") if isinstance(data, dict) else None
    if not isinstance(groups, dict):
        raise LLMResponseError("Missing extraction categories")
    # Ignore formatting spaces only within a reading block or subtitle line.
    source = comparison_key(text)
    terms = {}
    for category in CATEGORIES:
        words = groups.get(category)
        if not isinstance(words, list) or not all(isinstance(w, str) for w in words):
            raise LLMResponseError(f"Invalid extraction category {category}")
        for raw in words:
            word = _headword(raw)
            if word and comparison_key(word) in source:
                terms.setdefault(word, category)
    return terms


def collect_terms(terms, chunk_index, results):
    """Keep the first and last sources for the winning category, in reading order."""
    for chapter_index, extracted in enumerate(results):
        source = [chunk_index, chapter_index]
        for word, category in extracted.items():
            current = terms.get(word)
            if current is None or CATEGORIES.index(category) < CATEGORIES.index(
                current["category"]
            ):
                terms[word] = {"category": category, "sources": [source]}
            elif category == current["category"]:
                sources = current["sources"]
                if source not in sources:
                    sources.append(source)
                    sources.sort()
                    if len(sources) > 2:
                        sources.pop(1)


def contexts(word, text):
    """Expand matches within a single source excerpt, including adjacent dialogue."""
    passages = []
    start = 0
    matches = list(matching_spans(text, word))
    if not matches:
        return []
    for pos, end in (matches[0], matches[-1]):
        if pos < start:
            break
        left = max(start, pos - CONTEXT_RADIUS)
        right = min(len(text), end + CONTEXT_RADIUS)
        # Bound expansions even for prose without punctuation.
        while (
            left > max(start, pos - 2 * CONTEXT_RADIUS)
            and text[left - 1] not in "。！？\n"
        ):
            left -= 1
        limit = min(len(text), right + CONTEXT_RADIUS)
        while right < limit and text[right - 1] not in "。！？\n":
            right += 1
        passages.append(text[left:right].strip())
        start = right
    return passages


def _examples(word, sources, excerpts):
    passages = []
    for chunk, chapter in sources:
        for passage in contexts(word, excerpts[chunk][chapter]):
            if passage not in passages:
                passages.append(passage)
    return passages if len(passages) <= 2 else [passages[0], passages[-1]]


@lru_cache(maxsize=1)
def _resources(signature):
    dictionary = coverage.load_base_dictionary(signature)
    # Rank character alternatives by occurrence in longer dictionary pairs.
    # This is a prompt hint only. Never convert the source or a returned word.
    votes = defaultdict(Counter)
    for word, raw in dictionary.items():
        if len(word) < 2:
            continue
        for sense in raw["e"]:
            if "s" in sense:
                continue
            other = sense.get("t", word)
            if len(other) == len(word):
                for char, alt in zip(word, other):
                    votes[char][alt] += 1
                    if char != alt:
                        votes[alt][char] += 1
    return dictionary, votes


def resources():
    return _resources(tuple(coverage.file_signature(coverage.BASE_DICTIONARY)))


def _hint(char, dictionary, votes):
    options = {}
    for sense in dictionary.get(char, {}).get("e", []):
        alt = sense.get("t", sense.get("s", char))
        key = (alt, sense["p"])
        options.setdefault(key, []).append(sense["d"][0][:36])
    if not options:
        return char
    if len(options) == 1:
        return " ".join(next(iter(options)))
    ordered = sorted(options, key=lambda pair: -votes.get(char, {}).get(pair[0], 0))
    return {char: [f"{a} {p} ({'/'.join(options[a, p])})" for a, p in ordered]}


def _compound_spans(word, dictionary, syllables=None):
    """Prefer the whole word, then longer non-overlapping compounds, left to right."""
    used = set()
    for size in range(len(word), 1, -1):
        for start in range(len(word) - size + 1):
            end = start + size
            part = word[start:end]
            if part not in dictionary or not used.isdisjoint(range(start, end)):
                continue
            senses = dictionary[part]["e"]
            if syllables is not None:
                reading = "".join(syllables[start:end]).lower()
                senses = [e for e in senses if e["p"].lower() == reading]
                if senses and not _syllables_align(
                    part, syllables[start:end], dictionary
                ):
                    continue
            if senses:
                used.update(range(start, end))
                yield start, end, senses
                if len(used) == len(word):
                    return


def definition_prompt(words, terms, excerpts, resources, previous=None):
    dictionary, votes = resources
    items = []
    for word in words:
        category = terms[word]["category"]
        item = {
            "word": word,
            "category": category,
            "examples": _examples(word, terms[word]["sources"], excerpts),
            "hints": [_hint(c, dictionary, votes) for c in word],
        }
        senses = dictionary.get(word, {}).get("e", [])[:5]
        if not senses:
            compounds = {}
            for start, end, matches in _compound_spans(word, dictionary):
                part = word[start:end]
                compounds[part] = list(
                    dict.fromkeys(
                        (s.get("s", part), s.get("t", part), s["p"]) for s in matches
                    )
                )
            if compounds:
                item["compounds_simplified_traditional_pinyin"] = compounds
        if senses:
            pairs = [(s.get("t", s.get("s", word)), s["p"]) for s in senses]
            item["reading_and_spelling_options"] = list(dict.fromkeys(pairs))
            # An unrelated common noun gloss can displace an attested name.
            if (
                category == "fictional_terms_and_specialist_vocabulary"
                and len({a for a, _ in pairs}) > 1
            ):
                item["sense_options"] = [
                    (*pair, s["d"][0]) for pair, s in zip(pairs, senses, strict=True)
                ]
        if previous is not None:
            entry = previous.get(word)
            item.update(previous=entry, issues=issues(word, entry, dictionary))
        items.append(item)
    instruction = _DEFINITION_PROMPT
    if previous is not None:
        instruction += "Recheck each flagged field against the examples. Dictionary hints may be incomplete. Fix only actual errors and return a full entry for the original word.\n"
    return instruction + json.dumps(items, ensure_ascii=False) + "\n" + _REMINDER


def definitions(data, words):
    raw = data.get("words") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise LLMResponseError("Missing definition array")
    result = {}
    for row in raw:
        if not isinstance(row, dict) or not isinstance(row.get("word"), str):
            continue
        spelling = word = _headword(row["word"])
        if word not in words:
            key = comparison_key(word)
            matches = [w for w in words if comparison_key(w) == key]
            if len(matches) != 1:
                continue
            word = matches[0]
        entry = {
            k: v.strip()
            for k, v in row.items()
            if k in _ENTRY["properties"] and isinstance(v, str)
        }
        entry["word"] = word
        syllables = row.get("pinyin")
        entry["pinyin"] = (
            [s.strip() for s in syllables if not s.isspace()]
            if isinstance(syllables, list)
            and all(isinstance(s, str) for s in syllables)
            else []
        )
        # Positional validation needs separators as requested, even when
        # the reply omitted them. Never guess which of two spellings was meant.
        if CHINESE_RE.search(word):
            aligned = [c if c.isspace() or c in "·•・･" else None for c in word]
            if len(entry["pinyin"]) == len(word):
                for i, char in enumerate(word):
                    if char == "·" and entry["pinyin"][i] == "-":
                        entry["pinyin"][i] = "·"
            for field in ("simplified", "traditional", "pinyin"):
                if field not in entry:
                    continue
                parts = [
                    c for c in entry[field] if not c.isspace() and c not in "·•・･"
                ]
                if len(parts) == aligned.count(None):
                    it = iter(parts)
                    values = [c or next(it) for c in aligned]
                    entry[field] = values if field == "pinyin" else "".join(values)
        if spelling == word or word not in result:
            result[word] = entry
    return result


def _readings(dictionary, word):
    return {s["p"].lower() for s in dictionary.get(word, {}).get("e", [])}


def _without_tone(syllable):
    # Strip only the four tone marks, retaining the diaeresis in ü.
    return re.sub(
        r"[\u0304\u0301\u030c\u0300]",
        "",
        unicodedata.normalize("NFD", syllable.lower()),
    )


def _syllables_align(word, syllables, dictionary):
    # 方案 can be joined as fāngàn from either fāng + àn or fān + gàn.
    for char, syllable in zip(word, syllables, strict=True):
        readings = _readings(dictionary, char)
        if readings and _without_tone(syllable) not in map(_without_tone, readings):
            return False
    return True


def _pronunciation_warnings(word, syllables, dictionary):
    def hint(text, readings):
        return f"The dictionary lists {', '.join(sorted(readings))} for {text}."

    # A compound can explain a neutral tone, but its boundaries are uncertain.
    # For example, 谷子 (millet) can occur by coincidence in 鬼谷子.
    covered = set()
    for start, end, _ in _compound_spans(word, dictionary):
        part = word[start:end]
        readings = _readings(dictionary, part)
        part_syllables = syllables[start:end]
        if "".join(part_syllables).lower() not in readings:
            yield hint(part, readings)
            if part == word:
                return
        elif (part == word or len(readings) == 1) and _syllables_align(
            part, part_syllables, dictionary
        ):
            covered.update(range(start, end))
        # With multiple readings, keep character warnings (e.g. 西 in 东西两侧).

    for i, (char, syllable) in enumerate(zip(word, syllables, strict=True)):
        if i not in covered:
            readings = _readings(dictionary, char)
            if readings and syllable.lower() not in readings:
                yield hint(char, readings)


def usable_reading(word, syllables):
    if not CHINESE_RE.search(word):
        return True
    return len(syllables) == len(word) and all(
        bool(
            re.fullmatch(r"[a-zA-ZüÜêÊ\u0300-\u036f]+", unicodedata.normalize("NFD", s))
        )
        if CHINESE_RE.fullmatch(c)
        else s == c
        for c, s in zip(word, syllables, strict=True)
    )


def usable_pair(word, entry):
    simplified = entry.get("simplified", "")
    traditional = entry.get("traditional", "")
    if not len(simplified) == len(traditional) == len(word):
        return False
    # A mixed source may use either script at each position.
    for char, s, t in zip(word, simplified, traditional, strict=True):
        if char not in (s, t):
            return False
        if s != t and not (CHINESE_RE.fullmatch(s) and CHINESE_RE.fullmatch(t)):
            return False
    return True


def _spelling_spans(word, dictionary, syllables):
    covered = set()
    if syllables:
        for start, end, senses in _compound_spans(word, dictionary, syllables):
            covered.update(range(start, end))
            yield start, end, senses, "".join(syllables[start:end])
    for i, char in enumerate(word):
        if i in covered:
            continue
        senses = dictionary.get(char, {}).get("e", [])
        if not senses:
            continue
        reading = syllables[i] if syllables else ""
        matching = [e for e in senses if e["p"].lower() == reading.lower()]
        # Unknown pronunciation already gets a warning. Keep all spelling options.
        yield i, i + 1, matching or senses, reading if matching else ""


def _reverse_mapping(dictionary, source, simplified, traditional, readings):
    if source == simplified:
        other, field = traditional, "s"
    elif source == traditional:
        other, field = simplified, "t"
    else:
        return False
    return any(
        sense.get(field) == source and sense["p"] in readings
        for sense in dictionary.get(other, {}).get("e", [])
    )


def issues(word, entry, dictionary):
    """Check spelling against the selected reading when the dictionary knows it."""
    if entry is None:
        return {"word": "Missing definition for the requested spelling"}
    errors = {}
    if not entry.get("english_meaning"):
        errors["english_meaning"] = "Missing English definition"
    syllables = entry["pinyin"]
    aligned = usable_reading(word, syllables) and (
        not syllables or bool(CHINESE_RE.search(word))
    )
    if not aligned:
        errors["pinyin"] = "Check syllable count, alignment and punctuation"
    elif syllables:
        warnings = list(_pronunciation_warnings(word, syllables, dictionary))
        if warnings:
            errors["pinyin"] = warnings
    if not usable_pair(word, entry):
        errors["spelling"] = (
            "Preserve the source word and supply both Chinese spellings"
        )
    else:
        for start, end, senses, reading in _spelling_spans(
            word, dictionary, syllables if aligned else []
        ):
            part = word[start:end]
            s = entry["simplified"][start:end]
            t = entry["traditional"][start:end]
            # Prefer surname readings (Zhōng vs zhōng) when case distinguishes
            # senses. Other proper names may capitalize ordinary readings.
            if reading:
                senses = [e for e in senses if e["p"] == reading] or senses
            pairs = {(e.get("s", part), e.get("t", part)) for e in senses}
            if pairs and (s, t) not in pairs:
                # Some variants are listed only under the other spelling.
                if reading and _reverse_mapping(
                    dictionary, part, s, t, {e["p"] for e in senses}
                ):
                    continue
                options = " or ".join(
                    a if a == b else f"{a} → {b}" for a, b in sorted(pairs)
                )
                subject = f"{part} pronounced {reading}" if reading else part
                errors.setdefault("spelling", []).append(
                    f"For {subject}, the dictionary lists {options} (Simplified → Traditional)."
                )
    return errors


def apply_correction(word, original, replacement, dictionary):
    if not original or not replacement:
        return original or replacement
    result = original.copy()
    # A repaired reading can expose or resolve a spelling mismatch.
    for field in ("english_meaning", "pinyin", "spelling"):
        if field not in issues(word, result, dictionary):
            continue
        keys = ("traditional", "simplified") if field == "spelling" else (field,)
        trial = {**result, **{k: replacement.get(k, "") for k in keys}}
        if field == "pinyin" and CHINESE_RE.search(word):
            # Only a whole-word reading can override usable pinyin.
            if usable_reading(word, trial["pinyin"]) and (
                not usable_reading(word, original["pinyin"])
                or (
                    "".join(trial["pinyin"]).lower() in _readings(dictionary, word)
                    and _syllables_align(word, trial["pinyin"], dictionary)
                )
            ):
                result = trial
        elif field not in issues(word, trial, dictionary) or (
            field == "spelling"
            and not usable_pair(word, original)
            and usable_pair(word, trial)
        ):
            result = trial
    return result


def _warning_definitions(problems):
    for field, label in (("pinyin", "pronunciation"), ("spelling", "spelling")):
        details = problems.get(field)
        if not details:
            continue
        if isinstance(details, list):
            message = " ".join(dict.fromkeys(details))
        elif field == "spelling":
            message = "The generated entry did not provide a usable script counterpart."
        else:
            message = "The generated reading did not match the headword."
        yield f"⚠️ Check {label}. {message}"


def publish(terms, entries, dictionary):
    words = {}
    warnings = {}
    failed = []
    for word in terms:
        entry = entries.get(word)
        problems = issues(word, entry, dictionary)
        if problems:
            warnings[word] = problems
        if (
            not entry
            or not entry.get("english_meaning")
            or not usable_reading(word, entry["pinyin"])
        ):
            failed.append(word)
            continue
        sense = {
            "p": "".join(entry["pinyin"]) if CHINESE_RE.search(word) else "",
            "d": [entry["english_meaning"], *_warning_definitions(problems)],
        }
        if "spelling" not in problems:
            if word != entry["traditional"]:
                sense["t"] = entry["traditional"]
            if word != entry["simplified"]:
                sense["s"] = entry["simplified"]
        words[word] = {"e": [sense], "llm": True}
    return words, warnings, failed
