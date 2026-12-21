from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import logging
import os
import re
import tempfile
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import TypedDict

from core.logging_config import configure_logging
from scripts.browser_dictionary import pack_dictionary

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = PROJECT_ROOT / "static" / "dict.json"

# CC-CEDICT's verified MDBG download forbids scripted access. The project
# editor provides this machine-readable, non-verified export under the same
# CC BY-SA 4.0 license.
DEFAULT_CEDICT_URL = "https://cc-cedict.org/editor/editor_export_cedict.php?c=zip"
DEFAULT_BCC_URL = (
    "https://bcc.blcu.edu.cn/api/datasets/multi_domain_total_word_freq.txt/download"
)
DEFAULT_SUBTLEX_URL = "https://doi.org/10.1371/journal.pone.0010729.s002"
DEFAULT_NAER_URL = (
    "https://coct.naer.edu.tw/file/files/"
    + urllib.parse.quote("通用詞頻表 - 定稿1141208.xlsx")
    + "?download=true"
)

DOWNLOAD_TIMEOUT_SECONDS = 180
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
USER_AGENT = "Mogao dictionary builder"

PINYIN_SYLLABLE_RE = re.compile(r"([a-zA-ZüÜ:]+)([1-5])")
TONE_MARKS = ("\u0304", "\u0301", "\u030c", "\u0300", "")
CEDICT_ENTRY_RE = re.compile(r"(\S+)\s+(\S+)\s+\[\[?(.*?)\]\]?\s+/(.*)/")
VARIANT_REFERENCE_RE = re.compile(
    r"(?:[^\[\]]*\s)?variant of\s+([^\s\[\]]+)\[\[?([^\[\]]+)\]\]?",
    re.IGNORECASE,
)

configure_logging()
logger = logging.getLogger(__name__)


class DictionaryEntry(TypedDict):
    traditional: str
    simplified: str
    pinyin: str
    definitions: list[str]


def _tone_marked_syllable(match: re.Match[str]) -> str:
    base, tone = match.groups()
    # CC-CEDICT distinguishes proper names (Hou4) from common words (hou4).
    base = (
        base.replace("u:", "ü").replace("U:", "Ü").replace("v", "ü").replace("V", "Ü")
    )
    lower = base.lower()

    marked_index = -1
    for character in ("a", "e", "o"):
        if character in lower:
            marked_index = lower.find(character)
            break
    if marked_index == -1:
        for index in range(len(base) - 1, -1, -1):
            if lower[index] in "iuü":
                marked_index = index
                break

    # In vowel-less syllables the nasal itself carries the tone.
    if lower in {"m", "n", "ng", "hm", "hng"}:
        marked_index = 1 if lower.startswith("h") else 0
    if marked_index == -1:
        return base

    # Some tones (e.g. m4) have no precomposed Unicode character.
    mark = TONE_MARKS[int(tone) - 1]
    split = marked_index + 1
    return unicodedata.normalize("NFC", base[:split] + mark + base[split:])


def convert_pinyin_tone(pinyin: str) -> str:
    return PINYIN_SYLLABLE_RE.sub(_tone_marked_syllable, pinyin).replace(" ", "")


def read_source(source: str, description: str) -> bytes:
    parsed = urllib.parse.urlparse(source)
    if parsed.scheme in {"http", "https"}:
        logger.info("Downloading %s", description)
        request = urllib.request.Request(source, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(
            request, timeout=DOWNLOAD_TIMEOUT_SECONDS
        ) as response:
            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > MAX_DOWNLOAD_BYTES:
                raise ValueError(
                    f"{description} is larger than the "
                    f"{MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB limit"
                )
            data = response.read(MAX_DOWNLOAD_BYTES + 1)
        if len(data) > MAX_DOWNLOAD_BYTES:
            raise ValueError(
                f"{description} is larger than the "
                f"{MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB limit"
            )
        return data

    path = Path(source).expanduser()
    logger.info("Reading %s from %s", description, path)
    return path.read_bytes()


def _zip_members(data: bytes) -> list[tuple[str, bytes]]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return [
            (member.filename, archive.read(member))
            for member in archive.infolist()
            if not member.is_dir()
        ]


def _select_archive_member(
    data: bytes,
    *,
    preferred_names: tuple[str, ...],
    description: str,
) -> tuple[str, bytes]:
    members = _zip_members(data)
    for preferred_name in preferred_names:
        for name, content in members:
            if Path(name).name.lower() == preferred_name.lower():
                return name, content
    if len(members) == 1:
        return members[0]
    available = ", ".join(name for name, _ in members)
    raise ValueError(f"Could not identify {description} in archive; found: {available}")


def cedict_text(data: bytes) -> str:
    if data.startswith(b"PK\x03\x04"):
        name, data = _select_archive_member(
            data,
            preferred_names=(
                "cedict_ts.u8",
                "cedict_1_0_ts_utf-8_mdbg.txt",
            ),
            description="a CC-CEDICT text file",
        )
        logger.info("Using CC-CEDICT archive member %s", name)
    elif data.startswith(b"\x1f\x8b"):
        data = gzip.decompress(data)
    return data.decode("utf-8-sig")


def load_dictionary(source: str) -> dict[str, list[DictionaryEntry]]:
    logger.info("Loading CC-CEDICT")
    dictionary: defaultdict[str, list[DictionaryEntry]] = defaultdict(list)
    skipped_lines = 0

    for line in cedict_text(read_source(source, "CC-CEDICT")).splitlines():
        if line.startswith("#") or not line.strip():
            continue
        match = CEDICT_ENTRY_RE.fullmatch(line)
        if not match:
            skipped_lines += 1
            continue

        traditional, simplified, pinyin, definitions = match.groups()
        entry: DictionaryEntry = {
            "traditional": traditional,
            "simplified": simplified,
            "pinyin": pinyin,
            "definitions": definitions.split("/"),
        }
        dictionary[simplified].append(entry)
        if traditional != simplified:
            dictionary[traditional].append(entry)

    if skipped_lines:
        logger.warning("Skipped %d unrecognized CC-CEDICT lines", skipped_lines)
    logger.info("CC-CEDICT loaded: %d written forms", len(dictionary))
    return dictionary


def _rank_counts(counts: dict[str, int]) -> dict[str, int]:
    ranked: dict[str, int] = {}
    previous_count: int | None = None
    previous_rank = 0
    for position, (term, count) in enumerate(
        sorted(counts.items(), key=lambda item: (-item[1], item[0])), start=1
    ):
        if count != previous_count:
            previous_rank = position
            previous_count = count
        ranked[term] = previous_rank
    return ranked


def load_bcc_frequency(source: str, valid_terms: set[str]) -> dict[str, int]:
    logger.info("Loading BCC multi-domain word frequencies")
    data = read_source(source, "BCC frequencies")
    if data.startswith(b"PK\x03\x04"):
        name, data = _select_archive_member(
            data,
            preferred_names=("multi_domain_total_word_freq.txt",),
            description="the BCC word-frequency CSV",
        )
        logger.info("Using BCC archive member %s", name)

    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig")))
    if reader.fieldnames is None or not {"token", "count"}.issubset(reader.fieldnames):
        raise ValueError("BCC data must contain token and count columns")

    counts: dict[str, int] = {}
    for row in reader:
        term = row["token"]
        if term not in valid_terms:
            continue
        try:
            count = int(row["count"])
        except (TypeError, ValueError):
            continue
        if count > 0:
            counts[term] = max(count, counts.get(term, 0))

    ranks = _rank_counts(counts)
    logger.info("BCC frequencies loaded: %d dictionary terms", len(ranks))
    return ranks


def load_subtlex_frequency(source: str, valid_terms: set[str]) -> dict[str, int]:
    logger.info("Loading SUBTLEX-CH word frequencies")
    data = read_source(source, "SUBTLEX-CH frequencies")
    if data.startswith(b"PK\x03\x04"):
        name, data = _select_archive_member(
            data,
            preferred_names=("SUBTLEX-CH-WF",),
            description="the SUBTLEX-CH word-frequency table",
        )
        logger.info("Using SUBTLEX-CH archive member %s", name)

    rows = csv.reader(io.StringIO(data.decode("gb18030")), delimiter="\t")
    try:
        next(rows)
        next(rows)
        header = next(rows)
    except StopIteration as error:
        raise ValueError("SUBTLEX-CH table is missing its header") from error

    try:
        word_index = header.index("Word")
        count_index = header.index("WCount")
    except ValueError as error:
        raise ValueError(
            "SUBTLEX-CH data must contain Word and WCount columns"
        ) from error

    counts: dict[str, int] = {}
    for row in rows:
        if len(row) <= max(word_index, count_index):
            continue
        term = row[word_index]
        if term not in valid_terms:
            continue
        try:
            count = int(row[count_index])
        except ValueError:
            continue
        if count > 0:
            counts[term] = max(count, counts.get(term, 0))

    ranks = _rank_counts(counts)
    logger.info("SUBTLEX-CH frequencies loaded: %d dictionary terms", len(ranks))
    return ranks


def load_naer_frequency(source: str, valid_terms: set[str]) -> dict[str, int]:
    """Read the combined rank and word from columns A and B of NAER's 通用詞頻表."""
    data = read_source(source, "NAER Taiwan Mandarin frequencies")
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    ranks: dict[str, int] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        strings = []
        if "xl/sharedStrings.xml" in archive.namelist():
            table = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            strings = ["".join(item.itertext()) for item in table]

        def value(cell: ET.Element) -> str:
            if cell.get("t") == "inlineStr":
                return "".join(cell.itertext())
            text = cell.findtext(ns + "v", "")
            return strings[int(text)] if cell.get("t") == "s" else text

        # Stream the sheet so we never hold all twelve columns in memory.
        with archive.open("xl/worksheets/sheet1.xml") as sheet:
            header = True
            for _, row in ET.iterparse(sheet):
                if row.tag != ns + "row":
                    continue
                cells = row[:2]
                row.clear()
                if len(cells) != 2 or [c.get("r", "")[:1] for c in cells] != ["A", "B"]:
                    raise ValueError("Expected NAER rank and word in columns A and B")
                rank, word = map(value, cells)
                if header:
                    if "".join(rank.split()) != "綜合序位" or word != "詞":
                        raise ValueError("Expected NAER headers 綜合序位 and 詞")
                    header = False
                elif word in valid_terms:
                    ranks[word] = int(rank)
    if header:
        raise ValueError("Empty NAER frequency table")
    logger.info("NAER frequencies loaded: %d dictionary terms", len(ranks))
    return ranks


def _load_yomitan_json(data: bytes, valid_terms: set[str]) -> dict[str, float]:
    entries = json.loads(data.decode("utf-8-sig"))
    ranks: dict[str, float] = {}
    for entry in entries:
        if not isinstance(entry, list) or len(entry) < 3 or entry[1] != "freq":
            continue
        term, value = entry[0], entry[2]
        if (
            term in valid_terms
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value > 0
        ):
            ranks[term] = min(float(value), ranks.get(term, float("inf")))
    return ranks


def load_yomitan_frequency(source: str, valid_terms: set[str]) -> dict[str, float]:
    parsed = urllib.parse.urlparse(source)
    if parsed.scheme not in {"http", "https"}:
        path = Path(source).expanduser()
        if path.is_dir():
            ranks: dict[str, float] = {}
            files = sorted(path.rglob("*term_meta_bank*.json"))
            if not files:
                raise ValueError(f"No Yomitan term metadata banks found in {path}")
            for file_path in files:
                for term, rank in _load_yomitan_json(
                    file_path.read_bytes(), valid_terms
                ).items():
                    ranks[term] = min(rank, ranks.get(term, float("inf")))
            logger.info("Custom frequencies loaded: %d dictionary terms", len(ranks))
            return ranks

    data = read_source(source, "custom Yomitan frequencies")
    if data.startswith(b"PK\x03\x04"):
        ranks: dict[str, float] = {}
        members = [
            (name, content)
            for name, content in _zip_members(data)
            if "term_meta_bank" in Path(name).name and name.endswith(".json")
        ]
        if not members:
            raise ValueError("No Yomitan term metadata banks found in archive")
        for _name, content in members:
            for term, rank in _load_yomitan_json(content, valid_terms).items():
                ranks[term] = min(rank, ranks.get(term, float("inf")))
    else:
        ranks = _load_yomitan_json(data, valid_terms)
    logger.info("Custom frequencies loaded: %d dictionary terms", len(ranks))
    return ranks


def _normalized_ranks(scores: dict[str, int | float]) -> dict[str, float]:
    if not scores:
        return {}

    normalized: dict[str, float] = {}
    previous_score: int | float | None = None
    previous_rank = 0
    ordered = sorted(scores.items(), key=lambda item: (item[1], item[0]))
    total = len(ordered)
    for position, (term, score) in enumerate(ordered, start=1):
        if score != previous_score:
            previous_rank = position
            previous_score = score
        normalized[term] = previous_rank / total
    return normalized


def combine_frequency_ranks(
    sources: list[dict[str, int | float]],
) -> dict[str, int]:
    """Normalize source ranks, take their harmonic mean, then rerank terms."""
    scores_by_term: defaultdict[str, list[float]] = defaultdict(list)
    for source in sources:
        for term, rank in _normalized_ranks(source).items():
            scores_by_term[term].append(rank)

    combined_scores = {
        term: len(scores) / sum(1.0 / score for score in scores)
        for term, scores in scores_by_term.items()
    }
    combined_ranks: dict[str, int] = {}
    previous_score: float | None = None
    previous_rank = 0
    for position, (term, score) in enumerate(
        sorted(combined_scores.items(), key=lambda item: (item[1], item[0])),
        start=1,
    ):
        if score != previous_score:
            previous_rank = position
            previous_score = score
        combined_ranks[term] = previous_rank
    logger.info("Combined frequencies: %d dictionary terms", len(combined_ranks))
    return combined_ranks


def is_redundant_variant(
    pinyin: str,
    definition: str,
    defined_headwords: set[tuple[str, str, str]],
) -> bool:
    """Check whether the referenced headword is already defined in this lookup."""
    match = VARIANT_REFERENCE_RE.fullmatch(definition.strip())
    if not match:
        return False
    written_form, reference_pinyin = match.groups()
    traditional, _, simplified = written_form.partition("|")
    reading = "".join(reference_pinyin.split())
    return (
        reading == pinyin
        and (
            traditional,
            simplified or traditional,
            reading,
        )
        in defined_headwords
    )


def lookup_rank(
    word: str, entries: list[DictionaryEntry], measured: dict[str, int]
) -> int | None:
    """Approximate missing ranks using only directly paired, measured spellings."""
    if word in measured:
        return measured[word]
    return min(
        (
            measured[form]
            for entry in entries
            for form in (entry["traditional"], entry["simplified"])
            if form in measured
        ),
        default=None,
    )


def build_senses(word: str, entries: list[DictionaryEntry]) -> list[dict[str, object]]:
    # A reference stays visible unless this spelling already exposes a
    # definition for the referenced pair of headwords and reading.
    defined_headwords = {
        (
            entry["traditional"],
            entry["simplified"],
            "".join(entry["pinyin"].split()),
        )
        for entry in entries
        if any(
            definition.strip()
            and not VARIANT_REFERENCE_RE.fullmatch(definition.strip())
            for definition in entry["definitions"]
        )
    }
    compact_entries = []
    for entry in entries:
        pinyin = "".join(entry["pinyin"].split())
        definitions = [
            PINYIN_SYLLABLE_RE.sub(_tone_marked_syllable, definition)
            for definition in entry["definitions"]
            if not is_redundant_variant(pinyin, definition, defined_headwords)
        ]
        if not definitions:
            continue
        sense = {"p": convert_pinyin_tone(entry["pinyin"]), "d": definitions}
        if word != entry["traditional"]:
            sense["t"] = entry["traditional"]
        elif word != entry["simplified"]:
            sense["s"] = entry["simplified"]
        compact_entries.append(sense)
    return compact_entries


def build_output(
    dictionary: dict[str, list[DictionaryEntry]],
    base_ranks: dict[str, int],
    traditional_ranks: dict[str, int] | None,
    custom_terms: set[str],
) -> dict[str, dict[str, object]]:
    output: dict[str, dict[str, object]] = {}
    measured: dict[str, int] = {}
    for word, entries in dictionary.items():
        senses = build_senses(word, entries)
        if not senses:
            continue
        output[word] = {"e": senses}

        # Only visible senses determine the preferred script. For example, 著
        # simplifies to 着, while 后 is also the Simplified spelling of 後.
        prefers_traditional = any("s" in sense for sense in senses) and not any(
            "t" in sense for sense in senses
        )
        if (
            prefers_traditional
            and traditional_ranks is not None
            and word in traditional_ranks
        ):
            measured[word] = traditional_ranks[word]
        elif word in base_ranks and (
            traditional_ranks is None or not prefers_traditional or word in custom_terms
        ):
            measured[word] = base_ranks[word]
        elif traditional_ranks is not None and word in traditional_ranks:
            measured[word] = traditional_ranks[word]

    # An inherited rank must never become evidence for a second hop.
    for word, item in output.items():
        item["f"] = lookup_rank(word, dictionary[word], measured)
    return output


def _write_file(destination: Path, payload: bytes) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        dir=destination.parent, prefix=f".{destination.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(file_descriptor, "wb") as output_file:
            output_file.write(payload)
        os.replace(temporary_name, destination)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise
    logger.info("Saved %s (%.1f MB)", destination, len(payload) / (1024 * 1024))


def save_output(output: dict, destination: Path, *, binary_only: bool = False) -> None:
    binary = gzip.compress(pack_dictionary(output), compresslevel=6, mtime=0)
    if not binary_only:
        _write_file(
            destination,
            json.dumps(output, ensure_ascii=False, separators=(",", ":")).encode(),
        )
    _write_file(destination.with_suffix(".bin.gz"), binary)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Build Mogao's popup dictionary from CC-CEDICT and frequency data. "
            "Sources may be URLs or local files."
        )
    )
    parser.add_argument(
        "--cedict",
        default=DEFAULT_CEDICT_URL,
        metavar="SOURCE",
        help="CC-CEDICT text, gzip, or ZIP source",
    )
    parser.add_argument(
        "--bcc",
        default=DEFAULT_BCC_URL,
        metavar="SOURCE",
        help="BCC multi-domain CSV or ZIP source",
    )
    parser.add_argument(
        "--subtlex",
        default=DEFAULT_SUBTLEX_URL,
        metavar="SOURCE",
        help="SUBTLEX-CH-WF file or ZIP source",
    )
    parser.add_argument(
        "--naer",
        default=DEFAULT_NAER_URL,
        metavar="SOURCE",
        help="NAER Taiwan Mandarin general frequency table (XLSX)",
    )
    parser.add_argument(
        "--without-naer",
        action="store_true",
        help="exclude the default NAER frequency source",
    )
    parser.add_argument(
        "--without-bcc",
        action="store_true",
        help="exclude the default BCC frequency source",
    )
    parser.add_argument(
        "--without-subtlex",
        action="store_true",
        help="exclude the default SUBTLEX-CH frequency source",
    )
    parser.add_argument(
        "--frequency",
        action="append",
        default=[],
        metavar="SOURCE",
        help=("add a Yomitan term-meta JSON file, directory, or ZIP; may be repeated"),
    )
    parser.add_argument(
        "--binary-only",
        action="store_true",
        help="rebuild the browser .bin.gz from the existing output JSON without downloading sources",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"output file (default: {DEFAULT_OUTPUT})",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.binary_only:
        output = json.loads(args.output.read_text(encoding="utf-8"))
        save_output(output, args.output.resolve(), binary_only=True)
        return
    dictionary = load_dictionary(args.cedict)
    simplified_terms = {
        entry["simplified"] for entries in dictionary.values() for entry in entries
    }

    frequency_sources: list[dict[str, int | float]] = []
    if not args.without_bcc:
        frequency_sources.append(load_bcc_frequency(args.bcc, simplified_terms))
    if not args.without_subtlex:
        frequency_sources.append(load_subtlex_frequency(args.subtlex, simplified_terms))

    # Custom dictionaries can measure either spelling.
    valid_terms = set(dictionary)
    custom_terms: set[str] = set()
    for source in args.frequency:
        custom = load_yomitan_frequency(source, valid_terms)
        frequency_sources.append(custom)
        custom_terms.update(custom)

    base_ranks = combine_frequency_ranks(frequency_sources)
    traditional_ranks = None
    if not args.without_naer:
        traditional_terms = {
            entry["traditional"] for entries in dictionary.values() for entry in entries
        }
        traditional_ranks = combine_frequency_ranks(
            [load_naer_frequency(args.naer, traditional_terms)]
        )
    output = build_output(dictionary, base_ranks, traditional_ranks, custom_terms)
    save_output(output, args.output.resolve())


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        logger.error("Dictionary build cancelled")
        raise SystemExit(1)
