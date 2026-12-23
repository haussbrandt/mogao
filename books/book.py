# Portions derived from reader 3 by Andrej Karpathy.
# Licensed under the MIT license; see THIRD_PARTY_NOTICES

import hashlib
import os
import pickle
import posixpath
import shutil
import tempfile
import uuid
import zipfile
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

import ebooklib
import nh3
from bs4 import BeautifulSoup
from ebooklib import epub

from core.characters import count_chinese_characters
from core.config import settings
from core.language import (
    chinese_tag,
    display_language,
    first_script_tag,
    title_language,
)

ALLOWED_BOOK_EXTENSIONS = (".epub", ".md", ".markdown", ".txt", ".html", ".htm")


class BookValidationError(ValueError):
    """Raised when an uploaded book file is invalid, unsupported, or unreadable."""


UNSAFE_LINK_SCHEMES = {"data", "javascript", "vbscript"}

ALLOWED_EPUB_TAGS = {
    "a",
    "b",
    "blockquote",
    "br",
    "code",
    "del",
    "div",
    "em",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "i",
    "img",
    "li",
    "ol",
    "p",
    "pre",
    "rp",
    "rt",
    "ruby",
    "s",
    "span",
    "strong",
    "sub",
    "sup",
    "table",
    "tbody",
    "td",
    "tfoot",
    "th",
    "thead",
    "tr",
    "u",
    "ul",
}

DISCARDED_EPUB_TAGS = {
    "audio",
    "button",
    "canvas",
    "embed",
    "form",
    "iframe",
    "input",
    "math",
    "nav",
    "noscript",
    "object",
    "script",
    "select",
    "style",
    "svg",
    "template",
    "textarea",
    "video",
}


def _filter_relative_epub_url(url: str) -> str | None:
    """Keep only application-generated internal EPUB URLs."""
    target = urlsplit(url)
    if target.netloc:
        return None
    if not target.path and target.fragment:
        return url
    if target.path.startswith("/read/"):
        return url
    if target.path.startswith("images/"):
        return url
    return None


def _filter_epub_attribute(tag: str, attribute: str, value: str) -> str | None:
    """Restrict image sources to files extracted into the book's image directory."""
    if tag != "img" or attribute != "src":
        return value

    target = urlsplit(value)
    path = PurePosixPath(target.path)
    if (
        target.scheme
        or target.netloc
        or target.query
        or target.fragment
        or len(path.parts) != 2
        or path.parts[0] != "images"
        or path.parts[1] in {"", ".", ".."}
    ):
        return None
    return value


EPUB_HTML_CLEANER = nh3.Cleaner(
    tags=ALLOWED_EPUB_TAGS,
    clean_content_tags=DISCARDED_EPUB_TAGS,
    attributes={
        "*": {"dir", "id", "lang", "title"},
        "a": {"href"},
        "img": {"alt", "height", "src", "width"},
        "li": {"value"},
        "ol": {"start"},
        "td": {"colspan", "rowspan"},
        "th": {"colspan", "rowspan"},
    },
    attribute_filter=_filter_epub_attribute,
    url_schemes={"http", "https", "mailto"},
    url_relative=_filter_relative_epub_url,
    link_rel="noopener noreferrer",
)


@dataclass
class Metadata:
    title: str
    authors: list[str]
    identifiers: list[str]
    language: str | None = None
    display_language: str = "zh"
    title_language: str | None = None

    def generate_key(self) -> uuid.UUID:
        # Keep IDs stable when unrelated metadata fields are added.
        id_source = f"{self.title}{sorted(self.authors)}{sorted(self.identifiers)}"
        return uuid.uuid5(uuid.NAMESPACE_DNS, id_source)


@dataclass
class ChapterContent:
    """
    Represents a physical file in the EPUB (Spine Item).
    A single file might contain multiple logical chapters (TOC entries).
    """

    id: str
    href: str
    title: str
    content: str
    text: str
    order: int
    chapter_characters: int
    language: str | None = None


@dataclass
class TOCEntry:
    """Represents a logical entry in the navigation sidebar."""

    title: str
    href: str
    file_href: str
    anchor: str
    children: list["TOCEntry"] = field(default_factory=list)


@dataclass
class Book:
    metadata: Metadata
    spine: list[ChapterContent]
    toc: list[TOCEntry]
    images: dict[str, str]
    processed_at: str
    character_count: int = 0
    cover_image: str | None = None

    def detect_languages(self) -> None:
        counts = Counter()
        for chapter in self.spine:
            chapter_counts = Counter(chapter.text)
            counts.update(chapter_counts)
            # Some EPUBs repeat the same incorrect language tag on every chapter.
            if chapter.language:
                chapter.language = display_language(chapter_counts, chapter.language)
        metadata = self.metadata
        metadata.display_language = display_language(counts, metadata.language or "zh")
        metadata.title_language = title_language(
            metadata.title, metadata.display_language
        )


def _process_metadata(ebook):
    title = ebook.get_metadata("DC", "title")
    title = title[0][0] if title else None
    if not title or not title.strip():
        title = "Untitled"
    authors = ebook.get_metadata("DC", "creator")
    authors = [author[0] for author in authors] if authors else []

    identifiers = ebook.get_metadata("DC", "identifier")
    identifiers = [identifier[0] for identifier in identifiers] if identifiers else []
    languages = ebook.get_metadata("DC", "language")
    language = first_script_tag(value for value, _ in languages)
    return Metadata(title, authors, identifiers, language)


def extract_plain_text(soup: BeautifulSoup) -> str:
    text = soup.get_text(separator=" ")
    return " ".join(text.split())


def normalize_epub_path(path: str) -> str:
    """Return a decoded, archive-relative EPUB path."""
    return posixpath.normpath(unquote(path).lstrip("/"))


def rewrite_internal_links(
    soup: BeautifulSoup,
    current_href: str,
    book_id: uuid.UUID,
    spine_indices: dict[str, int],
) -> None:
    """Rewrite EPUB document links to routes understood by the reader."""
    current_path = normalize_epub_path(current_href)
    current_directory = posixpath.dirname(current_path)

    for link in soup.find_all("a", href=True):
        original_href = link.get("href")
        if not isinstance(original_href, str) or not original_href:
            continue

        try:
            target = urlsplit(original_href)
        except ValueError:
            continue

        scheme = target.scheme.lower()
        if scheme in UNSAFE_LINK_SCHEMES:
            del link["href"]
            continue
        if scheme or target.netloc:
            continue

        if target.path:
            decoded_path = unquote(target.path)
            if decoded_path.startswith("/"):
                target_path = normalize_epub_path(decoded_path)
            else:
                target_path = normalize_epub_path(
                    posixpath.join(current_directory, decoded_path)
                )
        else:
            target_path = current_path

        chapter_index = spine_indices.get(target_path)
        if chapter_index is None:
            continue

        if target_path == current_path and target.fragment and not target.query:
            link["href"] = f"#{target.fragment}"
            continue

        rewritten_href = f"/read/{book_id}/{chapter_index}"
        if target.query:
            rewritten_href += f"?{target.query}"
        if target.fragment:
            rewritten_href += f"#{target.fragment}"
        link["href"] = rewritten_href


def parse_toc_recursive(toc_list):
    """
    Recursively parses the TOC structure from ebooklib.
    """
    result = []

    for item in toc_list:
        # ebooklib TOC items are either `Link` objects or tuples (Section, [Children])
        if isinstance(item, tuple):
            section, children = item
            entry = TOCEntry(
                title=section.title,
                href=section.href,
                file_href=section.href.split("#")[0],
                anchor=section.href.split("#")[1] if "#" in section.href else "",
                children=parse_toc_recursive(children),
            )
            result.append(entry)
        elif isinstance(item, epub.Link):
            entry = TOCEntry(
                title=item.title,
                href=item.href,
                file_href=item.href.split("#")[0],
                anchor=item.href.split("#")[1] if "#" in item.href else "",
            )
            result.append(entry)
        # Note: ebooklib sometimes returns direct Section objects without children
        elif isinstance(item, epub.Section):
            entry = TOCEntry(
                title=item.title,
                href=item.href,
                file_href=item.href.split("#")[0],
                anchor=item.href.split("#")[1] if "#" in item.href else "",
            )
            result.append(entry)

    return result


def get_fallback_toc(book_obj):
    """
    If TOC is missing, build a flat one from the Spine.
    """
    toc = []
    for item in book_obj.get_items():
        if item.get_type() == ebooklib.ITEM_DOCUMENT:
            name = item.get_name()
            title = (
                item.get_name()
                .replace(".html", "")
                .replace(".xhtml", "")
                .replace("_", " ")
                .title()
            )
            toc.append(TOCEntry(title=title, href=name, file_href=name, anchor=""))
    return toc


def file_sha256(path: Path | str) -> str:
    """Return the hex SHA-256 digest of a file without loading it all into RAM."""
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_identifiers(metadata: Metadata, path: Path | str) -> Metadata:
    """Populate a stable content-hash identifier when a file provides none."""
    if not metadata.identifiers:
        metadata.identifiers = [f"sha256:{file_sha256(path)}"]
    return metadata


@contextmanager
def stage_book_dir(library_dir: Path | str, unique_key: uuid.UUID):
    """Create a staging directory inside library_dir, cleaning it up on error."""
    library_path = Path(library_dir)
    library_path.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(
        tempfile.mkdtemp(prefix=f".staging-{unique_key}-", dir=library_path)
    )
    images_dir = staging_dir / "images"
    images_dir.mkdir(exist_ok=True)
    try:
        yield staging_dir, images_dir
    finally:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)


def finalize_and_save_book(
    *,
    metadata: Metadata,
    spine_chapters: list[ChapterContent],
    toc_structure: list[TOCEntry],
    image_map: dict[str, str],
    cover_image: str | None,
    staging_dir: Path,
    library_dir: Path | str,
    unique_key: uuid.UUID,
) -> Book:
    """Build Book, detect languages, pickle into staging_dir, and swap into library_dir."""
    total_characters = sum(chapter.chapter_characters for chapter in spine_chapters)
    processed_book = Book(
        metadata,
        spine_chapters,
        toc_structure,
        image_map,
        datetime.now().isoformat(),
        character_count=total_characters,
        cover_image=cover_image,
    )
    processed_book.detect_languages()

    pickle_path = staging_dir / "book.pkl"
    with pickle_path.open("wb") as file:
        pickle.dump(processed_book, file)

    library_path = Path(library_dir)
    output_dir = library_path / str(unique_key)
    backup_dir: Path | None = None
    if output_dir.exists():
        backup_dir = Path(
            tempfile.mkdtemp(prefix=f".backup-{unique_key}-", dir=library_path)
        )
        backup_dir.rmdir()
        output_dir.rename(backup_dir)

    try:
        staging_dir.rename(output_dir)
    except Exception:
        if backup_dir is not None and backup_dir.exists() and not output_dir.exists():
            backup_dir.rename(output_dir)
        raise
    else:
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)

    return processed_book


def _generate_epub_book(path: Path, library_dir: Path | str) -> Book:
    try:
        ebook = epub.read_epub(str(path))
    except (zipfile.BadZipFile, epub.EpubException, KeyError, OSError) as error:
        raise BookValidationError("Invalid or corrupted EPUB file") from error

    metadata = ensure_identifiers(_process_metadata(ebook), path)
    unique_key = metadata.generate_key()

    with stage_book_dir(library_dir, unique_key) as (staging_dir, images_dir):
        image_map: dict[str, str] = {}
        cover_image_filename = None
        for item in ebook.get_items():
            if item.get_type() in (ebooklib.ITEM_IMAGE, ebooklib.ITEM_COVER):
                original_fname = os.path.basename(item.get_name())
                safe_fname = "".join(
                    [
                        c
                        for c in original_fname
                        if c.isalpha() or c.isdigit() or c in "._-"
                    ]
                ).strip()
                if not safe_fname or safe_fname in {".", ".."}:
                    continue

                if (
                    item.get_type() == ebooklib.ITEM_COVER
                    or "cover" in safe_fname
                    or item.id == "cover-image"
                ):
                    cover_image_filename = safe_fname

                local_path = images_dir / safe_fname
                with open(local_path, "wb") as f:
                    f.write(item.get_content())

                # EPUBs are inconsistent about using full image paths or basenames.
                rel_path = f"images/{safe_fname}"
                image_map[item.get_name()] = rel_path
                image_map[original_fname] = rel_path

        toc_structure = parse_toc_recursive(ebook.toc)
        if not toc_structure:
            toc_structure = get_fallback_toc(ebook)

        spine_chapters = []
        spine_indices: dict[str, int] = {}
        for item_id, _ in ebook.spine:
            item = ebook.get_item_with_id(item_id)
            if item and item.get_type() == ebooklib.ITEM_DOCUMENT:
                spine_indices[normalize_epub_path(item.get_name())] = len(spine_indices)

        for spine_item in ebook.spine:
            item_id, _linear = spine_item
            item = ebook.get_item_with_id(item_id)

            if not item:
                continue

            if item.get_type() == ebooklib.ITEM_DOCUMENT:
                # get_content() rebuilds html and body without their source languages.
                raw_content = item.content.decode("utf-8", errors="ignore")
                soup = BeautifulSoup(raw_content, "html.parser")

                for element in soup.select(r"[lang], [xml\:lang]"):
                    lang = element.get("lang", element.get("xml:lang"))
                    element["lang"] = chinese_tag(lang) or lang

                for img in soup.find_all(["img", "image"]):
                    src = img.get("src") or img.get("xlink:href") or img.get("href")
                    if not src:
                        continue

                    src_decoded = unquote(src)
                    filename = os.path.basename(src_decoded)

                    new_src = None
                    if src_decoded in image_map:
                        new_src = image_map[src_decoded]
                    elif filename in image_map:
                        new_src = image_map[filename]

                    if new_src:
                        if img.name == "img":
                            img["src"] = new_src
                        elif img.has_attr("xlink:href"):
                            img["xlink:href"] = new_src
                        else:
                            img["href"] = new_src

                rewrite_internal_links(
                    soup,
                    item.get_name(),
                    unique_key,
                    spine_indices,
                )

                body = soup.find("body")
                chapter_language = first_script_tag(
                    node.get("lang") for node in (body, soup.html) if node
                )
                if body:
                    html_fragment = "".join(str(child) for child in body.contents)
                else:
                    html_fragment = str(soup)

                final_html = EPUB_HTML_CLEANER.clean(html_fragment)
                clean_soup = BeautifulSoup(final_html, "html.parser")
                chapter_text = extract_plain_text(clean_soup)
                chapter_characters = count_chinese_characters(chapter_text)
                chapter_index = spine_indices[normalize_epub_path(item.get_name())]
                chapter = ChapterContent(
                    id=item_id,
                    href=item.get_name(),
                    title=f"Section {chapter_index + 1}",
                    content=final_html,
                    text=chapter_text,
                    order=chapter_index,
                    chapter_characters=chapter_characters,
                    language=chapter_language,
                )
                spine_chapters.append(chapter)

        if not spine_chapters:
            raise BookValidationError("EPUB file contains no readable chapters")

        return finalize_and_save_book(
            metadata=metadata,
            spine_chapters=spine_chapters,
            toc_structure=toc_structure,
            image_map=image_map,
            cover_image=cover_image_filename,
            staging_dir=staging_dir,
            library_dir=library_dir,
            unique_key=unique_key,
        )


def generate_book(
    path: Path | str,
    library_dir: Path | str,
    *,
    original_filename: str | None = None,
) -> Book:
    from books.formats import (
        generate_html_book,
        generate_markdown_book,
        generate_text_book,
    )

    book_path = Path(path)
    extension = Path(original_filename or book_path.name).suffix.lower()

    if extension == ".epub":
        return _generate_epub_book(book_path, library_dir)
    if extension in {".md", ".markdown"}:
        return generate_markdown_book(book_path, library_dir, original_filename)
    if extension in {".html", ".htm"}:
        return generate_html_book(book_path, library_dir, original_filename)
    if extension == ".txt":
        return generate_text_book(book_path, library_dir, original_filename)

    allowed = ", ".join(ALLOWED_BOOK_EXTENSIONS)
    raise BookValidationError(f"Unsupported book format. Allowed formats: {allowed}")


if __name__ == "__main__":
    for path in Path("samples").glob("**/*.epub"):
        book = generate_book(path, settings.paths.library)
