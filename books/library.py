import json
import logging
import math
import os
import pickle
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache

from books.book import Book
from core.paths import (
    get_book_path,
    get_book_progress_path,
    get_book_settings_path,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BookSummary:
    """Lightweight book metadata cached for library views without pinning HTML."""

    title: str
    authors: tuple[str, ...]
    display_language: str
    title_language: str | None
    chapter_count: int
    character_count: int
    cover_image: str | None
    processed_at: str
    chapter_lengths: tuple[int, ...]


def _read_book_pickle(folder_name: str) -> Book | None:
    try:
        file_path = get_book_path(folder_name, "book.pkl")
    except ValueError:
        return None
    if not os.path.exists(file_path):
        return None

    try:
        with open(file_path, "rb") as f:
            return pickle.load(f)
    except Exception:
        logger.exception(f"Error loading book {folder_name}")
        return None


_cache_lock = threading.Lock()
_cache_generation = 0


@lru_cache(maxsize=10)
def _load_book_cached(generation: int, folder_name: str) -> Book | None:
    return _read_book_pickle(folder_name)


def load_book_cached(folder_name: str) -> Book | None:
    """
    Loads the book from the pickle file.
    Cached so we don't re-read the disk on every click.
    """
    with _cache_lock:
        generation = _cache_generation
    return _load_book_cached(generation, folder_name)


@lru_cache(maxsize=512)
def _load_book_summary(generation: int, folder_name: str) -> BookSummary | None:
    book = _read_book_pickle(folder_name)
    if not book:
        return None
    return BookSummary(
        title=book.metadata.title,
        authors=tuple(book.metadata.authors),
        display_language=book.metadata.display_language,
        title_language=book.metadata.title_language,
        chapter_count=len(book.spine),
        character_count=getattr(book, "character_count", 0),
        cover_image=getattr(book, "cover_image", None),
        processed_at=book.processed_at,
        chapter_lengths=tuple(
            max(0, getattr(chapter, "chapter_characters", 0)) for chapter in book.spine
        ),
    )


def load_book_summary(folder_name: str) -> BookSummary | None:
    """Caches lightweight book metadata without pinning full Book HTML in RAM."""
    with _cache_lock:
        generation = _cache_generation
    return _load_book_summary(generation, folder_name)


def load_book_chapter_lengths(folder_name: str) -> tuple[int, ...] | None:
    """Returns cached per-chapter character counts without pinning full Book HTML."""
    summary = load_book_summary(folder_name)
    if not summary:
        return None
    return summary.chapter_lengths


def clear_book_cache() -> None:
    """Clears all cached book data after library mutations."""
    global _cache_generation
    with _cache_lock:
        _cache_generation += 1
        _load_book_cached.cache_clear()
        _load_book_summary.cache_clear()


def save_progress(book_id: str, chapter_index: int, scroll_percentage: float = 0.0):
    """Saves the current reading progress to the book's progress file."""
    try:
        path = get_book_progress_path(book_id)
        with open(path, "w") as f:
            json.dump(
                {
                    "chapter_index": chapter_index,
                    "scroll_percentage": scroll_percentage,
                },
                f,
            )
    except Exception:
        logger.exception(f"Error saving progress for book {book_id}")


def load_progress(book_id: str):
    """Loads the last read chapter reading progress from file."""
    # TODO: Create a class for this, so there is never a possible mismatch between save and load
    default_progress = {"chapter_index": 0, "scroll_percentage": 0.0}
    try:
        path = get_book_progress_path(book_id)
        if os.path.exists(path):
            with open(path, "r") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
            logger.warning("Ignoring invalid progress data for book %s", book_id)
    except Exception:
        logger.exception(f"Error loading progress for book {book_id}")
    return default_progress


def book_progress(chapter_lengths: Sequence[int], progress: dict) -> dict:
    """Return library progress and the position within the current coverage marker."""
    if not chapter_lengths or not isinstance(progress, dict):
        return {"progress_percentage": 0, "coverage_position": None}

    try:
        chapter_index = int(progress.get("chapter_index", 0))
    except (TypeError, ValueError, OverflowError):
        chapter_index = 0
    chapter_index = max(0, min(chapter_index, len(chapter_lengths) - 1))

    try:
        scroll_percentage = float(progress.get("scroll_percentage", 0.0))
    except (TypeError, ValueError, OverflowError):
        scroll_percentage = 0.0
    if not math.isfinite(scroll_percentage):
        scroll_percentage = 0.0
    scroll_percentage = max(0.0, min(100.0, scroll_percentage))

    sanitized_lengths = [max(0, length) for length in chapter_lengths]
    total_chars = sum(sanitized_lengths)
    if total_chars > 0:
        read_chars = sum(sanitized_lengths[:chapter_index]) + sanitized_lengths[
            chapter_index
        ] * (scroll_percentage / 100.0)
        ratio = read_chars / total_chars
    else:
        ratio = (chapter_index + scroll_percentage / 100.0) / len(sanitized_lengths)

    # Coverage skips sections without Chinese text, including image-only covers.
    return {
        "progress_percentage": round(max(0.0, min(1.0, ratio)) * 100),
        "coverage_position": {
            "marker": sum(length > 0 for length in sanitized_lengths[:chapter_index]),
            "percent": scroll_percentage if sanitized_lengths[chapter_index] else 0,
        },
    }


def load_settings() -> dict:
    try:
        path = get_book_settings_path()
        if os.path.exists(path):
            with open(path, "r") as f:
                return json.load(f)
    except Exception:
        logger.exception("Error loading book library settings")
    return {}


def save_settings(preferences: dict):
    try:
        path = get_book_settings_path()
        with open(path, "w") as f:
            json.dump(preferences, f)
    except Exception:
        logger.exception("Error saving book library settings")
