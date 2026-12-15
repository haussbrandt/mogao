import json
import logging
import os
import pickle
from collections import Counter
from functools import lru_cache
from typing import Optional

from books.book import Book, ChapterContent
from core.language import display_language, title_language
from core.paths import (
    get_book_path,
    get_book_progress_path,
    get_book_settings_path,
)

logger = logging.getLogger(__name__)


@lru_cache(maxsize=10)
def load_book_cached(folder_name: str) -> Optional[Book]:
    """
    Loads the book from the pickle file.
    Cached so we don't re-read the disk on every click.
    """
    try:
        file_path = get_book_path(folder_name, "book.pkl")
    except ValueError:
        return None
    if not os.path.exists(file_path):
        return None

    try:
        with open(file_path, "rb") as f:
            book = pickle.load(f)
        return book
    except Exception:
        logger.exception(f"Error loading book {folder_name}")
        return None


@lru_cache(maxsize=1024)
def book_languages(folder_name: str, processed_at: str) -> tuple[str, str | None]:
    """Cache the book and title languages separately from the full books.

    The import timestamp invalidates the result when a book is replaced.
    """
    book = load_book_cached(folder_name)
    if not book:
        return "zh", None
    counts = Counter()
    for chapter in book.spine:
        counts.update(chapter.text)
    language = display_language(counts, book.metadata.language or "zh")
    return language, title_language(book.metadata.title, language)


def chapter_language(chapter: ChapterContent, book_language: str) -> str:
    if not chapter.language:
        return book_language
    # Scrapers sometimes put the same incorrect html lang on every chapter.
    return display_language(Counter(chapter.text), chapter.language)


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
                return json.load(f)
    except Exception:
        logger.exception(f"Error loading progress for book {book_id}")
    return default_progress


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
