"""Parsers for non-EPUB text book formats (Markdown, HTML, TXT)."""

import base64
import binascii
import hashlib
import html as html_lib
import os
import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote, urlsplit

import charset_normalizer
from bs4 import (
    BeautifulSoup,
    Comment,
    Declaration,
    Doctype,
    NavigableString,
    ProcessingInstruction,
    Tag,
)
from markdown_it import MarkdownIt

from books.book import (
    ALLOWED_EPUB_TAGS,
    DISCARDED_EPUB_TAGS,
    EPUB_HTML_CLEANER,
    UNSAFE_LINK_SCHEMES,
    Book,
    BookValidationError,
    ChapterContent,
    Metadata,
    TOCEntry,
    ensure_identifiers,
    extract_plain_text,
    finalize_and_save_book,
    stage_book_dir,
)
from core import coverage
from core.characters import count_chinese_characters
from core.language import chinese_tag, first_script_tag

TXT_FALLBACK_CHUNK_CHARS = 20_000
CHINESE_ENCODINGS = {"gb18030", "gbk", "gb2312", "big5", "big5hkscs", "cp950"}
ALLOWED_DATA_IMAGE_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/avif": ".avif",
}
_HTML_CHARSET_ALIASES = {
    "gb2312": "gb18030",
    "gbk": "gb18030",
    "big5": "big5hkscs",
    "cp950": "big5hkscs",
}
_BLOCK_WRAPPER_TAGS = {
    "address",
    "article",
    "aside",
    "dd",
    "details",
    "dl",
    "dt",
    "figcaption",
    "figure",
    "footer",
    "header",
    "main",
    "section",
    "summary",
}
_NON_CONTENT_STRINGS = (Comment, Declaration, Doctype, ProcessingInstruction)
_CONTROL_BYTES = bytes(set(range(1, 32)) - {9, 10, 11, 12, 13, 27})

_DATA_IMAGE_RE = re.compile(
    r"^data:(image/[a-z0-9.+-]+)\s*;\s*base64\s*,(.*)$", re.IGNORECASE | re.DOTALL
)
_CJK_CHAR_RE = re.compile(r"[\u3000-\u303f\u3400-\u9fff\uf900-\ufaff\uff00-\uffef]")
_NON_ASCII_RUN_RE = re.compile(r"[^\x00-\x7f]+")
_HTML_CHARSET_RE = re.compile(
    rb"""<meta\b[^>]*?\bcharset\s*=\s*["']?\s*([A-Za-z0-9._-]+)""", re.IGNORECASE
)
_MARKDOWN_PARSER = MarkdownIt("commonmark", {"html": True}).enable(
    ["table", "strikethrough"]
)

_TXT_TITLE_META_RE = re.compile(r"^(?:Title|书名|書名)\s*[:：]\s*(.+)$", re.IGNORECASE)
_TXT_AUTHOR_META_RE = re.compile(r"^(?:Author|作者)\s*[:：]\s*(.+)$", re.IGNORECASE)
_SEPARATOR_RE = re.compile(r"^(?:[-=*_~—─━＝－＊·•★☆◆◇]\s*){3,}$")
_INLINE_FRAME_RE = re.compile(
    r"^(?:[=\-*~—─━＝－＊【\[]\s*){1,}(.*?)(?:\s*[=\-*~—─━＝－＊】\]]){1,}$"
)
_CHINESE_NUM = r"[零〇一二三四五六七八九十百千万萬亿億两兩0-9０-９]+"
_TXT_HEADING_RES = (
    re.compile(
        rf"^(?:正文[\s　]+)?第\s*{_CHINESE_NUM}\s*[章回节節卷部集篇幕折话話]"
        rf"(?:$|[\s　:：.、\-—·【\[（(].*|\S{{1,25}}$)"
    ),
    re.compile(rf"^[卷篇部]\s*{_CHINESE_NUM}(?:$|[\s　:：.、\-—].*)"),
    re.compile(
        r"^(?:序章|序言|序幕|楔子|前言|引子|自序|总序|總序|尾声|尾聲|后记|後記"
        r"|终章|終章|大结局|大結局|番外(?:$|[\s　:：·\-—0-9０-９一二三四五六七八九十].*))$"
    ),
    re.compile(
        r"^(?:(?:CHAPTER|Chapter|PART|Part|BOOK|Book|SECTION|Section)\s+"
        r"(?:[0-9]+|[IVXLCDM]+|[A-Za-z]{1,15})(?:$|[\s:.\-—].*)"
        r"|(?:PROLOGUE|Prologue|EPILOGUE|Epilogue|PREFACE|Preface|INTRODUCTION|Introduction))$"
    ),
)
_SENTENCE_END_PUNCT = tuple("。！？….,!?;；:：、”」』\"'")
_HEADING_BAD_END = tuple("。，；、")
_HEADING_BAD_START = tuple("“「『\"'")


def _default_title(path: Path, original_filename: str | None) -> str:
    name = os.path.basename(original_filename) if original_filename else path.name
    return Path(name).stem.strip() or "Untitled"


def _make_chapter(
    order: int,
    title: str,
    content: str,
    text: str,
    language: str | None = None,
) -> tuple[ChapterContent, TOCEntry]:
    href = f"section-{order + 1}.html"
    chapter = ChapterContent(
        id=f"section-{order + 1}",
        href=href,
        title=title,
        content=content,
        text=text,
        order=order,
        chapter_characters=count_chinese_characters(text),
        language=language,
    )
    return chapter, TOCEntry(title=title, href=href, file_href=href, anchor="")


def _chunk_by_weight[T](
    items: list[T],
    text_of: Callable[[T], str],
    title: str,
    max_chars: int = TXT_FALLBACK_CHUNK_CHARS,
) -> list[tuple[str, list[T]]]:
    """Split items on element boundaries only when total length exceeds max_chars."""
    texts = [text_of(item) for item in items]
    combined = " ".join(texts)
    non_ws = len("".join(combined.split()))
    han_total = count_chinese_characters(combined)
    prefer_han = non_ws > 0 and (han_total / non_ws) >= 0.2
    if (han_total if prefer_han else non_ws) <= max_chars:
        return [(title, items)]

    chunks: list[tuple[str, list[T]]] = []
    current: list[T] = []
    current_weight = 0
    for item, text in zip(items, texts, strict=True):
        weight = (
            count_chinese_characters(text) if prefer_han else len("".join(text.split()))
        )
        if current and current_weight + weight > max_chars:
            chunks.append((f"Section {len(chunks) + 1}", current))
            current, current_weight = [item], weight
        else:
            current.append(item)
            current_weight += weight
    if current:
        chunks.append((f"Section {len(chunks) + 1}", current))
    return chunks if len(chunks) > 1 else [(title, items)]


# --- Encoding detection ---


def _chinese_decode_score(text: str) -> float:
    """Score up to 2,000 non-ASCII characters using Mogao's cached base dictionary."""
    sig = coverage.file_signature(coverage.BASE_DICTIONARY)
    dictionary = coverage.load_base_dictionary(tuple(sig)) if sig else {}
    score, seen = 0.0, 0
    for match in _NON_ASCII_RUN_RE.finditer(text):
        run = match.group(0)[: 2000 - seen]
        seen += len(run)
        if not dictionary:
            score += count_chinese_characters(run)
        else:
            for idx, ch in enumerate(run):
                if ch == "\ufffd" or "\ue000" <= ch <= "\uf8ff":
                    score -= 2.0
                    continue
                if (entry := dictionary.get(ch)) is not None:
                    score += 1.0 + 1.0 / (1.0 + (entry.get("f") or 50_000) / 1000.0)
                if idx + 1 < len(run) and run[idx : idx + 2] in dictionary:
                    score += 3.0
        if seen >= 2000:
            break
    return score


def _detect_html_declared_charset(raw: bytes) -> str | None:
    match = _HTML_CHARSET_RE.search(raw[:8192])
    if not match:
        return None
    declared = match.group(1).decode("ascii", errors="ignore").strip().lower()
    return _HTML_CHARSET_ALIASES.get(declared, declared) or None


def _normalize_decoded_text(text: str) -> str:
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        raise BookValidationError("Book file contains no readable text")
    return text


def decode_text_bytes(raw: bytes, *, declared_encoding: str | None = None) -> str:
    """Decode text bytes (UTF-8/16/32 and Chinese encodings), rejecting binary files."""
    if not raw:
        raise BookValidationError("Book file is empty")

    for boms, encoding in (
        ((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"), "utf-32"),
        ((b"\xff\xfe", b"\xfe\xff"), "utf-16"),
    ):
        if raw.startswith(boms):
            try:
                return _normalize_decoded_text(raw.decode(encoding))
            except UnicodeDecodeError as error:
                raise BookValidationError(
                    "Could not decode text file encoding"
                ) from error

    sample = raw[:65536]
    if b"\x00" in raw or (
        sum(byte in _CONTROL_BYTES for byte in sample) / len(sample) > 0.01
    ):
        raise BookValidationError("Binary files are not supported as text books")

    encodings_to_try = []
    if raw.startswith(b"\xef\xbb\xbf"):
        encodings_to_try.append("utf-8-sig")
    if declared_encoding:
        encodings_to_try.append(declared_encoding)
    encodings_to_try.append("utf-8-sig")
    for encoding in encodings_to_try:
        try:
            return _normalize_decoded_text(raw.decode(encoding))
        except (LookupError, UnicodeDecodeError):
            pass

    matches = list(charset_normalizer.from_bytes(raw))
    best_match = matches[0] if matches else None

    # Keep detector coherence scores first, then also try strict GB18030/Big5 decodes
    # in case charset_normalizer omitted them on short Chinese files.
    chinese_candidates: list[tuple[float, float, float, str]] = []
    seen_texts: set[str] = set()
    for match in matches:
        if (
            match.encoding in CHINESE_ENCODINGS
            and (decoded := str(match)) not in seen_texts
        ):
            seen_texts.add(decoded)
            chinese_candidates.append(
                (
                    -_chinese_decode_score(decoded),
                    match.chaos,
                    -match.coherence,
                    decoded,
                )
            )
    for encoding in ("gb18030", "big5hkscs"):
        try:
            decoded = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if decoded not in seen_texts and (score := _chinese_decode_score(decoded)) > 0:
            seen_texts.add(decoded)
            chinese_candidates.append((-score, 0.0, 0.0, decoded))

    if chinese_candidates and (
        best_match is None
        or best_match.encoding in CHINESE_ENCODINGS
        or best_match.coherence < 0.5
    ):
        return _normalize_decoded_text(
            min(chinese_candidates, key=lambda item: item[:3])[3]
        )
    if best_match is None:
        raise BookValidationError("Could not detect text file encoding")
    return _normalize_decoded_text(str(best_match))


# --- Markdown & HTML pipeline ---


def _strip_noise(soup: BeautifulSoup, root: Tag) -> None:
    """Remove HTML comments, processing instructions, disallowed tags, and hidden nodes."""
    for node in list(
        soup.find_all(string=lambda s: isinstance(s, _NON_CONTENT_STRINGS))
    ):
        node.extract()
    for tag in list(root.find_all(DISCARDED_EPUB_TAGS)):
        tag.decompose()
    for el in list(root.find_all(attrs={"hidden": True})):
        el.decompose()


def _serialize_node(node) -> str:
    if isinstance(node, _NON_CONTENT_STRINGS):
        return ""
    if isinstance(node, NavigableString):
        return html_lib.escape(str(node), quote=False)
    return str(node)


def _extract_data_uri_images(
    soup: BeautifulSoup,
    images_dir: Path,
    image_map: dict[str, str],
    seen_hashes: dict[str, str],
) -> None:
    """Extract inline base64 raster images into images/ and remove all other <img> tags."""
    for img in list(soup.find_all("img")):
        src = img.get("src")
        match = _DATA_IMAGE_RE.match(src.strip()) if isinstance(src, str) else None
        ext = ALLOWED_DATA_IMAGE_TYPES.get(match.group(1).lower()) if match else None
        if not match or not ext:
            img.decompose()
            continue
        try:
            payload = base64.b64decode(
                re.sub(r"\s+", "", match.group(2)), validate=True
            )
        except (binascii.Error, ValueError):
            img.decompose()
            continue
        if not payload:
            img.decompose()
            continue

        digest = hashlib.sha256(payload).hexdigest()
        rel_path = seen_hashes.get(digest)
        if rel_path is None:
            fname = f"img-{len(seen_hashes) + 1:04d}{ext}"
            (images_dir / fname).write_bytes(payload)
            rel_path = f"images/{fname}"
            seen_hashes[digest] = rel_path
            image_map[fname] = rel_path
        img["src"] = rel_path


def _is_meaningful_node(node) -> bool:
    if isinstance(node, _NON_CONTENT_STRINGS):
        return False
    return (
        bool(str(node).strip())
        if isinstance(node, NavigableString)
        else isinstance(node, Tag)
    )


def _node_has_body_content(node) -> bool:
    if isinstance(node, _NON_CONTENT_STRINGS):
        return False
    if isinstance(node, NavigableString):
        return bool(str(node).strip())
    return isinstance(node, Tag) and (
        node.name == "img" or bool(node.get_text(strip=True) or node.find("img"))
    )


def _unwrap_and_flatten(container: Tag) -> list:
    """Descend through single wrappers and flatten heading-led <section>/<article> tags."""
    current = container
    while True:
        meaningful = [c for c in current.contents if _is_meaningful_node(c)]
        if (
            len(meaningful) == 1
            and isinstance(meaningful[0], Tag)
            and meaningful[0].name in {"div", "main", "article", "section"}
        ):
            current = meaningful[0]
            continue
        break

    def flatten(nodes: list) -> list:
        out: list = []
        for node in nodes:
            if isinstance(node, Tag) and node.name in {"section", "article"}:
                inner = [c for c in node.contents if _is_meaningful_node(c)]
                if (
                    inner
                    and isinstance(inner[0], Tag)
                    and inner[0].name in {"h1", "h2", "h3"}
                ):
                    if node.get("id") and not inner[0].get("id"):
                        inner[0]["id"] = node["id"]
                    out.extend(flatten(list(node.contents)))
                    continue
            out.append(node)
        return out

    return flatten(list(current.contents))


def _split_html_nodes_into_sections(
    container: Tag,
    default_title: str,
    *,
    extract_lone_h1_title: bool = False,
) -> tuple[str | None, list[tuple[str, list]]]:
    """Split HTML flow nodes into chapters on the highest dividing heading level."""
    nodes = _unwrap_and_flatten(container)
    if not any(_is_meaningful_node(n) for n in nodes):
        return None, []

    heading_counts = {"h1": 0, "h2": 0, "h3": 0}
    first_h1_text: str | None = None
    for node in nodes:
        if isinstance(node, Tag) and node.name in heading_counts:
            heading_counts[node.name] += 1
            if node.name == "h1" and first_h1_text is None:
                first_h1_text = " ".join(node.get_text(" ").split()) or None

    extracted_title = (
        first_h1_text if extract_lone_h1_title and heading_counts["h1"] == 1 else None
    )
    split_tag = next(
        (tag for tag in ("h1", "h2", "h3") if heading_counts[tag] >= 2), None
    )
    if split_tag is None:
        return extracted_title, _chunk_by_weight(
            nodes,
            lambda n: n.get_text(" ") if isinstance(n, Tag) else str(n),
            extracted_title or default_title,
        )

    sections: list[tuple[str, list]] = []
    preamble: list = []
    current_title: str | None = None
    current_nodes: list = []

    for node in nodes:
        if isinstance(node, Tag) and node.name == split_tag:
            heading_text = (
                " ".join(node.get_text(" ").split()) or f"Section {len(sections) + 1}"
            )
            if current_title is None:
                if any(
                    not (isinstance(n, Tag) and n.name == "h1")
                    and _node_has_body_content(n)
                    for n in preamble
                ):
                    sections.append((extracted_title or default_title, preamble))
            else:
                sections.append((current_title, current_nodes))
            current_title, current_nodes = heading_text, [node]
        elif current_title is None:
            preamble.append(node)
        else:
            current_nodes.append(node)

    if current_title is not None:
        sections.append((current_title, current_nodes))

    # Merge heading-only stubs into the following section.
    merged: list[tuple[str, list]] = []
    for idx, (sec_title, sec_nodes) in enumerate(sections):
        has_body = any(
            not (
                isinstance(n, Tag)
                and n.name in {"h1", "h2", "h3", "h4", "h5", "h6", "hr"}
            )
            and _node_has_body_content(n)
            for n in sec_nodes
        )
        if not has_body and idx + 1 < len(sections):
            next_title, next_nodes = sections[idx + 1]
            sections[idx + 1] = (next_title, sec_nodes + next_nodes)
        else:
            merged.append((sec_title, sec_nodes))

    return extracted_title, merged or [(extracted_title or default_title, nodes)]


def _preserve_wrapper_ids(soup: BeautifulSoup) -> None:
    """Keep anchor IDs on disallowed wrapper tags by converting them to div/span before nh3."""
    for anchor in soup.find_all("a", attrs={"name": True}):
        if not anchor.get("id") and isinstance(anchor.get("name"), str):
            anchor["id"] = anchor["name"]
    for el in soup.find_all(id=True):
        if el.name not in ALLOWED_EPUB_TAGS and el.name not in DISCARDED_EPUB_TAGS:
            el.name = "div" if el.name in _BLOCK_WRAPPER_TAGS else "span"


def _rewrite_fragment_links_across_chapters(
    chapter_soups: list[BeautifulSoup], book_id
) -> set[int]:
    """Rewrite #anchor links across final retained chapters; return modified chapter indices."""
    id_to_chapter: dict[str, int] = {}
    for idx, soup in enumerate(chapter_soups):
        for el in soup.find_all(id=True):
            elem_id = el.get("id")
            if isinstance(elem_id, str) and elem_id and elem_id not in id_to_chapter:
                id_to_chapter[elem_id] = idx

    modified: set[int] = set()
    for idx, soup in enumerate(chapter_soups):
        for link in soup.find_all("a", href=True):
            href = link.get("href")
            if not isinstance(href, str) or not href:
                continue
            try:
                target = urlsplit(href)
            except ValueError:
                continue
            if target.scheme.lower() in UNSAFE_LINK_SCHEMES:
                del link["href"]
                modified.add(idx)
                continue
            if (
                target.scheme
                or target.netloc
                or target.path
                or target.query
                or not target.fragment
            ):
                continue
            frag = target.fragment
            target_idx = id_to_chapter.get(frag, id_to_chapter.get(unquote(frag)))
            new_href = (
                f"/read/{book_id}/{target_idx}#{frag}"
                if target_idx is not None and target_idx != idx
                else f"#{frag}"
            )
            if new_href != href:
                link["href"] = new_href
                modified.add(idx)
    return modified


def _build_html_book_from_tree(
    *,
    soup: BeautifulSoup,
    container: Tag,
    path: Path,
    library_dir: Path | str,
    title_hint: str | None,
    fallback_title: str,
    authors: list[str],
    language: str | None,
) -> Book:
    _strip_noise(soup, container)
    extracted_title, sections = _split_html_nodes_into_sections(
        container, title_hint or fallback_title, extract_lone_h1_title=not title_hint
    )
    metadata = ensure_identifiers(
        Metadata(
            title=title_hint or extracted_title or fallback_title,
            authors=authors,
            identifiers=[],
            language=language,
        ),
        path,
    )
    unique_key = metadata.generate_key()

    with stage_book_dir(library_dir, unique_key) as (staging_dir, images_dir):
        image_map: dict[str, str] = {}
        seen_hashes: dict[str, str] = {}
        retained: list[tuple[str, str, BeautifulSoup, str]] = []

        for idx, (sec_title, sec_nodes) in enumerate(sections):
            sec_soup = BeautifulSoup(
                "".join(_serialize_node(n) for n in sec_nodes), "html.parser"
            )
            for el in sec_soup.select(r"[lang], [xml\:lang]"):
                lang = el.get("lang", el.get("xml:lang"))
                el["lang"] = chinese_tag(lang) or lang
            _extract_data_uri_images(sec_soup, images_dir, image_map, seen_hashes)
            _preserve_wrapper_ids(sec_soup)

            cleaned_html = EPUB_HTML_CLEANER.clean(str(sec_soup))
            clean_soup = BeautifulSoup(cleaned_html, "html.parser")
            chapter_text = extract_plain_text(clean_soup)
            if chapter_text or clean_soup.find("img"):
                retained.append(
                    (
                        sec_title or f"Section {idx + 1}",
                        cleaned_html,
                        clean_soup,
                        chapter_text,
                    )
                )

        if not retained:
            raise BookValidationError("Book file contains no readable content")

        modified = _rewrite_fragment_links_across_chapters(
            [s for _, _, s, _ in retained], unique_key
        )
        spine_chapters: list[ChapterContent] = []
        toc_entries: list[TOCEntry] = []
        for order, (sec_title, cleaned_html, clean_soup, chapter_text) in enumerate(
            retained
        ):
            final_html = (
                EPUB_HTML_CLEANER.clean(str(clean_soup))
                if order in modified
                else cleaned_html
            )
            ch, toc = _make_chapter(
                order, sec_title, final_html, chapter_text, language
            )
            spine_chapters.append(ch)
            toc_entries.append(toc)

        return finalize_and_save_book(
            metadata=metadata,
            spine_chapters=spine_chapters,
            toc_structure=toc_entries,
            image_map=image_map,
            cover_image=None,
            staging_dir=staging_dir,
            library_dir=library_dir,
            unique_key=unique_key,
        )


def generate_markdown_book(
    path: Path, library_dir: Path | str, original_filename: str | None = None
) -> Book:
    text = decode_text_bytes(path.read_bytes())
    soup = BeautifulSoup(f"<div>{_MARKDOWN_PARSER.render(text)}</div>", "html.parser")
    assert soup.div is not None
    return _build_html_book_from_tree(
        soup=soup,
        container=soup.div,
        path=path,
        library_dir=library_dir,
        title_hint=None,
        fallback_title=_default_title(path, original_filename),
        authors=[],
        language=None,
    )


def generate_html_book(
    path: Path, library_dir: Path | str, original_filename: str | None = None
) -> Book:
    raw = path.read_bytes()
    soup = BeautifulSoup(
        decode_text_bytes(raw, declared_encoding=_detect_html_declared_charset(raw)),
        "html.parser",
    )

    title_tag = soup.find("title")
    title_text = " ".join(title_tag.get_text(" ").split()) if title_tag else ""
    if not title_text:
        og = soup.find("meta", attrs={"property": "og:title"})
        if og and isinstance(og.get("content"), str):
            title_text = " ".join(og["content"].split())

    authors = list(
        dict.fromkeys(
            " ".join(content.split())
            for tag in soup.find_all(
                "meta", attrs={"name": re.compile(r"^author$", re.IGNORECASE)}
            )
            if isinstance(content := tag.get("content"), str) and content.strip()
        )
    )

    lang_candidates: list[str | None] = [
        node.get("lang") or node.get("xml:lang")
        for node in (soup.body, soup.html)
        if node
    ]
    if (
        meta_lang := soup.find(
            "meta",
            attrs={"http-equiv": re.compile(r"^content-language$", re.IGNORECASE)},
        )
    ) and isinstance(meta_lang.get("content"), str):
        lang_candidates.extend(meta_lang["content"].split(","))

    container: Tag = soup.body if isinstance(soup.body, Tag) else soup
    if container is soup and soup.head:
        soup.head.decompose()

    return _build_html_book_from_tree(
        soup=soup,
        container=container,
        path=path,
        library_dir=library_dir,
        title_hint=title_text or None,
        fallback_title=_default_title(path, original_filename),
        authors=authors,
        language=first_script_tag(lang_candidates),
    )


# --- Plain text pipeline ---


def _is_separator_line(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped and _SEPARATOR_RE.match(stripped))


def _join_wrapped_lines(lines: list[str]) -> str:
    parts = [lines[0]]
    for line in lines[1:]:
        prev = parts[-1]
        sep = (
            ""
            if prev
            and line
            and (_CJK_CHAR_RE.match(prev[-1]) or _CJK_CHAR_RE.match(line[0]))
            else " "
        )
        parts.append(sep + line)
    return "".join(parts)


def _parse_txt_heading(line: str) -> str | None:
    stripped = line.strip(" \t\u3000\u00a0")
    if (
        not stripped
        or len(stripped) > 80
        or _is_separator_line(stripped)
        or stripped.startswith(_HEADING_BAD_START)
        or stripped.endswith(_HEADING_BAD_END)
    ):
        return None
    if frame := _INLINE_FRAME_RE.match(stripped):
        stripped = frame.group(1).strip(" \t\u3000\u00a0") or stripped
    if any(pattern.match(stripped) for pattern in _TXT_HEADING_RES):
        return " ".join(stripped.split())
    return None


def _extract_txt_metadata(text: str, fallback_title: str) -> tuple[str, list[str]]:
    title, authors = fallback_title, []
    for line in text.split("\n", 40)[:40]:
        stripped = line.strip(" \t\u3000")
        if not stripped or len(stripped) > 120:
            continue
        if title == fallback_title and (m := _TXT_TITLE_META_RE.match(stripped)):
            title = m.group(1).strip() or title
        elif (
            (m := _TXT_AUTHOR_META_RE.match(stripped))
            and (author := m.group(1).strip())
            and author not in authors
        ):
            authors.append(author)
    return title, authors


def _count_body_chars(lines: list[str], start: int, end: int) -> int:
    return sum(
        len(s)
        for line in lines[start:end]
        if (s := line.strip()) and not _is_separator_line(s)
    )


def _detect_txt_heading_splits(lines: list[str]) -> list[tuple[int, int, list[str]]]:
    """Return (start_line, last_heading_line, heading_titles) splits with TOC/adjacency guards."""
    raw = [(i, h) for i, line in enumerate(lines) if (h := _parse_txt_heading(line))]
    if len(raw) < 2:
        return []

    # Guard 1: Drop inline TOC blocks (3+ consecutive headings with no body text between them),
    # keeping the final heading (or volume+chapter pair) immediately before real body text.
    toc_indices: set[int] = set()
    i = 0
    while i < len(raw):
        j = i
        while (
            j + 1 < len(raw)
            and _count_body_chars(lines, raw[j][0] + 1, raw[j + 1][0]) == 0
        ):
            j += 1
        if j - i + 1 >= 3:
            keep_from = j + 1
            if _count_body_chars(lines, raw[j][0] + 1, len(lines)) > 0:
                keep_from = j
                for k in range(j, i, -1):
                    if any(
                        not lines[n].strip()
                        for n in range(raw[k - 1][0] + 1, raw[k][0])
                    ):
                        if j - k + 1 <= 2:
                            keep_from = k
                        break
            toc_indices.update(range(i, keep_from))
        i = j + 1

    candidates = [cand for idx, cand in enumerate(raw) if idx not in toc_indices]
    if len(candidates) < 2:
        return []

    # Guard 2: Merge adjacent headings with no body text between them (e.g. Volume + Chapter).
    merged: list[tuple[int, int, list[str]]] = []
    i = 0
    while i < len(candidates):
        first_line, first_title = candidates[i]
        last_line, titles = first_line, [first_title]
        while (
            i + 1 < len(candidates)
            and _count_body_chars(lines, candidates[i][0] + 1, candidates[i + 1][0])
            == 0
        ):
            i += 1
            last_line, next_title = candidates[i]
            if next_title != titles[-1]:
                titles.append(next_title)
        merged.append((first_line, last_line, titles))
        i += 1

    if merged and _count_body_chars(lines, merged[-1][1] + 1, len(lines)) == 0:
        merged.pop()
    return merged if len(merged) >= 2 else []


def _lines_to_txt_blocks(lines: list[str]) -> list[tuple[str, str]]:
    """Convert raw text lines into ('hr', '') or ('p', text) blocks."""
    groups: list[tuple[str, list[str]]] = []
    current: list[str] = []
    for line in lines:
        if not line.strip():
            if current:
                groups.append(("text", current))
                current = []
        elif _is_separator_line(line):
            if current:
                groups.append(("text", current))
                current = []
            if not groups or groups[-1][0] != "hr":
                groups.append(("hr", []))
        else:
            current.append(line)
    if current:
        groups.append(("text", current))

    blocks: list[tuple[str, str]] = []
    for kind, group in groups:
        if kind == "hr":
            blocks.append(("hr", ""))
        elif len(group) == 1:
            blocks.append(("p", group[0].strip()))
        elif any(line.startswith(("\u3000\u3000", "    ", "\t")) for line in group[1:]):
            para = [group[0].strip()]
            for line in group[1:]:
                if line.startswith(("\u3000\u3000", "    ", "\t")):
                    blocks.append(("p", _join_wrapped_lines(para)))
                    para = [line.strip()]
                else:
                    para.append(line.strip())
            blocks.append(("p", _join_wrapped_lines(para)))
        else:
            stripped = [line.strip() for line in group]
            non_final = stripped[:-1]
            cjk = sum(count_chinese_characters(line) for line in non_final)
            avg_len = sum(len(line) for line in non_final) / len(non_final)
            unended = sum(
                not line.endswith(_SENTENCE_END_PUNCT) for line in non_final
            ) / len(non_final)
            if (cjk > 0 and avg_len >= 15 and unended >= 0.5) or (
                cjk == 0 and avg_len >= 45 and unended >= 0.4
            ):
                blocks.append(("p", _join_wrapped_lines(stripped)))
            else:
                blocks.extend(("p", line) for line in stripped)
    return blocks


def _render_txt_chapter(
    headings: list[str], blocks: list[tuple[str, str]]
) -> tuple[str, str]:
    trimmed = list(blocks)
    while trimmed and trimmed[0][0] == "hr":
        trimmed.pop(0)
    while trimmed and trimmed[-1][0] == "hr":
        trimmed.pop()

    html_parts = [
        f"<{'h2' if idx == 0 else 'h3'}>{html_lib.escape(h)}</{'h2' if idx == 0 else 'h3'}>"
        for idx, h in enumerate(headings)
    ]
    text_parts = list(headings)
    for kind, content in trimmed:
        if kind == "hr":
            html_parts.append("<hr>")
        else:
            html_parts.append(f"<p>{html_lib.escape(content)}</p>")
            text_parts.append(content)
    return "\n".join(html_parts), " ".join(" ".join(text_parts).split())


def generate_text_book(
    path: Path, library_dir: Path | str, original_filename: str | None = None
) -> Book:
    text = decode_text_bytes(path.read_bytes())
    title, authors = _extract_txt_metadata(
        text, _default_title(path, original_filename)
    )
    lines = text.split("\n")
    splits = _detect_txt_heading_splits(lines)

    raw_chapters: list[tuple[str, list[str], list[tuple[str, str]]]] = []
    if splits:
        if _count_body_chars(lines, 0, splits[0][0]) > 0 and (
            preamble := _lines_to_txt_blocks(lines[: splits[0][0]])
        ):
            raw_chapters.append((title, [], preamble))
        for idx, (_start, last_heading, headings) in enumerate(splits):
            end = splits[idx + 1][0] if idx + 1 < len(splits) else len(lines)
            if blocks := _lines_to_txt_blocks(lines[last_heading + 1 : end]):
                raw_chapters.append((headings[-1], headings, blocks))
    else:
        chunks = _chunk_by_weight(
            _lines_to_txt_blocks(lines),
            lambda b: b[1] if b[0] == "p" else "",
            title,
        )
        raw_chapters = [
            (ch_title, [ch_title] if len(chunks) > 1 else [], blocks)
            for ch_title, blocks in chunks
        ]

    spine_chapters: list[ChapterContent] = []
    toc_entries: list[TOCEntry] = []
    for chapter_title, headings, blocks in raw_chapters:
        chapter_html, chapter_text = _render_txt_chapter(headings, blocks)
        if not chapter_text:
            continue
        ch, toc = _make_chapter(
            len(spine_chapters), chapter_title, chapter_html, chapter_text
        )
        spine_chapters.append(ch)
        toc_entries.append(toc)

    if not spine_chapters:
        raise BookValidationError("Text file contains no readable content")

    metadata = ensure_identifiers(
        Metadata(title=title, authors=authors, identifiers=[], language=None), path
    )
    unique_key = metadata.generate_key()
    with stage_book_dir(library_dir, unique_key) as (staging_dir, _images_dir):
        return finalize_and_save_book(
            metadata=metadata,
            spine_chapters=spine_chapters,
            toc_structure=toc_entries,
            image_map={},
            cover_image=None,
            staging_dir=staging_dir,
            library_dir=library_dir,
            unique_key=unique_key,
        )
