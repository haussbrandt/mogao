import asyncio
import hashlib
import json
import logging
import os
import pickle
import tempfile
from datetime import datetime
from itertools import batched

from core.characters import normalize_word_keys
from core.config import settings
from core.coverage import refresh_coverage
from core.paths import (
    get_book_dict_path,
    get_book_path,
    get_video_dict_path,
    get_video_path,
)
from integrations import dictionary_generation as generation
from integrations.llm_client import generate_json

logger = logging.getLogger(__name__)

RATE_LIMIT_PER_MIN = settings.dictionary_generation.requests_per_minute
MIN_INTERVAL_S = 60.0 / RATE_LIMIT_PER_MIN

# Global rate-limiter (shared across all concurrent processing tasks)
_rate_lock: asyncio.Lock | None = None
_last_request_at: float = 0.0
_dictionary_tasks: dict[tuple[str, str], asyncio.Task] = {}


def _cancel_job(key):
    task = _dictionary_tasks.pop(key, None)
    if task is not None:
        task.cancel()


def _schedule_job(key, job):
    # Register before starting so replacement and deletion also cancel queued jobs.
    _cancel_job(key)
    task = asyncio.create_task(job)
    _dictionary_tasks[key] = task

    def forget(completed):
        if _dictionary_tasks.get(key) is completed:
            _dictionary_tasks.pop(key)

    task.add_done_callback(forget)


def cancel_video_dictionary_job(video_id: str) -> None:
    _cancel_job(("videos", str(video_id)))


def schedule_video_dictionary_job(video_id: str, *, resume: bool = False) -> None:
    key = ("videos", str(video_id))
    _schedule_job(key, process_subtitles_background(key[1], resume=resume))


def cancel_book_dictionary_job(book_id: str) -> None:
    _cancel_job(("books", str(book_id)))


def schedule_book_dictionary_job(book_id: str, book, *, resume: bool = False) -> None:
    key = ("books", str(book_id))
    _schedule_job(key, process_book_background(key[1], book, resume=resume))


def _error_summary(error: Exception) -> str:
    message = " ".join(str(error).split())
    return (message or type(error).__name__)[:300]


def _get_rate_lock() -> asyncio.Lock:
    """Lazily create the asyncio.Lock inside an async context."""
    global _rate_lock
    if _rate_lock is None:
        _rate_lock = asyncio.Lock()
    return _rate_lock


def load_book_dict(book_id: str, *, internal: bool = False) -> dict:
    """Load book_dict.json, returning a safe default if missing/corrupt."""
    path = get_book_dict_path(book_id)
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                state = json.load(f)
                state["words"] = normalize_word_keys(state.get("words", {}))
                if not internal:
                    state.pop("work", None)
                return state
    except Exception:
        logger.exception(f"Error loading dictionary for book {book_id}")
    return {"status": "none", "words": {}, "processed_chunks": 0, "total_chunks": 0}


def _save_dict(path: str, data: dict) -> None:
    destination = os.fspath(path)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=os.path.dirname(destination) or ".",
            prefix=f"{os.path.basename(destination)}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            temporary_path = f.name
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(temporary_path, destination)
    except Exception:
        if temporary_path is not None:
            try:
                os.remove(temporary_path)
            except FileNotFoundError:
                pass
        raise


def _save_book_dict(book_id: str, data: dict) -> None:
    _save_dict(get_book_dict_path(book_id), data)


def load_video_dict(video_id: str, *, internal: bool = False) -> dict:
    """Load subtitles_dict.json, returning a safe default if missing/corrupt."""
    path = get_video_dict_path(video_id)
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                state = json.load(f)
                state["words"] = normalize_word_keys(state.get("words", {}))
                if not internal:
                    state.pop("work", None)
                return state
    except Exception:
        logger.exception(f"Error loading dictionary for video {video_id}")
    return {"status": "none", "words": {}, "processed_chunks": 0, "total_chunks": 0}


def _save_video_dict(video_id: str, data: dict) -> None:
    _save_dict(get_video_dict_path(video_id), data)


async def _rate_limited_wait() -> None:
    global _last_request_at
    lock = _get_rate_lock()
    async with lock:
        now = asyncio.get_event_loop().time()
        wait = MIN_INTERVAL_S - (now - _last_request_at)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_request_at = asyncio.get_event_loop().time()


async def _request(prompt, schema):
    await _rate_limited_wait()
    config = settings.dictionary_generation
    return await generate_json(
        base_url=config.base_url,
        api_key=os.environ["DICTIONARY_GENERATION_API_KEY"],
        model=config.llm,
        prompt=prompt,
        response_schema=schema,
        schema_name="dictionary_words",
        temperature=0.1,
        timeout=600,
    )


def _read_subtitles(item_id):
    with open(get_video_path(item_id, "subtitles.srt"), encoding="utf-8-sig") as file:
        return generation.subtitle_input(file.read())


async def process_book_background(book_id: str, book, resume: bool = False) -> None:
    if settings.dictionary_generation.enabled:
        await _run_dictionary_job(
            "books",
            book_id,
            lambda: generation.book_input(book.spine),
            load_book_dict,
            _save_book_dict,
            resume,
        )
        await refresh_coverage("books", book_id)


async def process_subtitles_background(video_id, resume: bool = False) -> None:
    if settings.dictionary_generation.enabled:
        item_id = str(video_id)
        await _run_dictionary_job(
            "videos",
            item_id,
            lambda: _read_subtitles(item_id),
            load_video_dict,
            _save_video_dict,
            resume,
        )
        await refresh_coverage("videos", item_id)


def _record_job_failure(
    job_label: str, item_id: str, error: Exception, load_state, save_state
) -> None:
    try:
        state = load_state(item_id, internal=True)
        state.update(
            status="error",
            last_error=_error_summary(error),
            updated_at=datetime.now().isoformat(),
        )
        save_state(item_id, state)
    except Exception:
        logger.exception("Could not save dictionary failure for %s", job_label)


def _fingerprint(excerpts):
    digest = hashlib.sha256()
    for chapters in excerpts:
        # Both the request and its chapter boundaries identify a saved source.
        digest.update(len(chapters).to_bytes(4))
        for chapter in chapters:
            digest.update(hashlib.sha256(chapter.encode()).digest())
    return digest.hexdigest()


def _start_stage(state, stage, total):
    state.update(
        stage=stage,
        total_chunks=total,
        processed_chunks=0,
        completed_indices=[],
        failed_chunks=[],
    )


async def _run_stage(state, units, fetch, merge, checkpoint):
    """Only mark a request complete once its result is in the same atomic checkpoint."""
    completed = set(state["completed_indices"])
    pending = iter(i for i in range(len(units)) if i not in completed)
    state["failed_chunks"] = []
    checkpoint()

    async def worker():
        for index in pending:
            try:
                result = await fetch(units[index])
            except Exception as error:
                logger.exception(
                    "Dictionary %s request %s failed", state["stage"], index + 1
                )
                state["failed_chunks"].append(index + 1)
                state["last_error"] = _error_summary(error)
                checkpoint()
                return
            merge(result)
            state["completed_indices"].append(index)
            state["processed_chunks"] += 1
            checkpoint()
            if state["failed_chunks"]:
                return

    # Limit in-flight prompts and response tasks even for very long novels.
    tasks = [
        asyncio.create_task(worker())
        for _ in range(min(6, len(units) - len(completed)))
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if state["failed_chunks"]:
        state["status"] = "error"
        checkpoint()
        return False
    return True


async def _run_dictionary_job(kind, item_id, prepare, load_state, save_state, resume):
    label = f"{kind}/{item_id}"
    state = load_state(item_id, internal=True) if resume else {}

    def checkpoint():
        state["updated_at"] = datetime.now().isoformat()
        save_state(item_id, state)

    try:
        if resume and state.get("status") == "done":
            return
        state.update(status="processing", words={})
        state.pop("last_error", None)
        checkpoint()
        excerpts = await asyncio.to_thread(prepare)
        signature = _fingerprint(excerpts)
        # Reuse completed requests only for the same text and chunk boundaries.
        if state.get("work", {}).get("signature") != signature:
            state.clear()
            state.update(
                status="processing",
                words={},
                started_at=datetime.now().isoformat(),
                work={"signature": signature, "terms": {}, "entries": {}},
            )
            _start_stage(state, "extract", len(excerpts))

        work = state["work"]
        terms = work["terms"]
        entries = work["entries"]

        async def extract(index):
            chapters = excerpts[index]
            data = await _request(*generation.extraction_request(chapters))
            return index, generation.extraction_results(data, chapters)

        def collect(result):
            generation.collect_terms(terms, *result)

        if state["stage"] == "extract":
            if not await _run_stage(
                state, range(len(excerpts)), extract, collect, checkpoint
            ):
                return
            work["batches"] = list(
                batched(sorted(terms), generation.DEFINITION_BATCH_SIZE)
            )
            _start_stage(state, "define", len(work["batches"]))
            checkpoint()

        lookup = await asyncio.to_thread(generation.resources) if terms else ({}, {})
        dictionary = lookup[0]

        async def define(batch):
            previous = entries if state["stage"] == "correct" else None
            prompt = await asyncio.to_thread(
                generation.definition_prompt, batch, terms, excerpts, lookup, previous
            )
            data = await _request(prompt, generation.DEFINITION_SCHEMA)
            return generation.definitions(data, batch)

        if state["stage"] == "define":
            if not await _run_stage(
                state, work["batches"], define, entries.update, checkpoint
            ):
                return
            flagged = [
                word
                for word in sorted(terms)
                if generation.issues(word, entries.get(word), dictionary)
            ]
            work["batches"] = list(batched(flagged, generation.CORRECTION_BATCH_SIZE))
            if flagged:
                _start_stage(state, "correct", len(work["batches"]))

        if state["stage"] == "correct":

            def correct(result):
                for word, replacement in result.items():
                    entries[word] = generation.apply_correction(
                        word, entries.get(word), replacement, dictionary
                    )

            if not await _run_stage(
                state, work["batches"], define, correct, checkpoint
            ):
                return

        words, warnings, failed = generation.publish(terms, entries, dictionary)
        if warnings:
            logger.warning("%s: unresolved dictionary issues: %s", label, warnings)
        state.pop("work")
        state.update(
            status="done",
            words=words,
            failed_words=failed,
            warnings=warnings,
            completed_at=datetime.now().isoformat(),
        )
        checkpoint()
        logger.info("%s: published %s generated entries", label, len(words))
    except Exception as error:
        logger.exception("Dictionary generation failed for %s", label)
        _record_job_failure(label, item_id, error, load_state, save_state)


def _mark_dictionary_retry_started(item_id: str, state: dict, save_state) -> None:
    state["status"] = "processing"
    state["failed_chunks"] = []
    state.pop("last_error", None)
    state["updated_at"] = datetime.now().isoformat()
    save_state(item_id, state)


def _read_book(path):
    with open(path, "rb") as file:
        return pickle.load(file)


def _needs_resume(path):
    try:
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
    except (FileNotFoundError, ValueError):
        return True
    return not isinstance(data, dict) or data.get("status") in ("processing", "error")


def schedule_book_dictionary_retry(book_id: str) -> bool:
    if not settings.dictionary_generation.enabled:
        return False

    state = load_book_dict(book_id, internal=True)
    if state.get("status") != "error":
        return False

    book_path = get_book_path(book_id, "book.pkl")
    book = _read_book(book_path)

    _mark_dictionary_retry_started(book_id, state, _save_book_dict)
    schedule_book_dictionary_job(book_id, book, resume=True)
    return True


def schedule_video_dictionary_retry(video_id: str) -> bool:
    if not settings.dictionary_generation.enabled or not settings.video.enabled:
        return False

    state = load_video_dict(video_id, internal=True)
    if state.get("status") != "error":
        return False

    subtitles_path = get_video_path(video_id, "subtitles.srt")
    if not os.path.isfile(subtitles_path):
        raise FileNotFoundError(subtitles_path)

    _mark_dictionary_retry_started(video_id, state, _save_video_dict)
    schedule_video_dictionary_job(video_id, resume=True)
    return True


async def resume_interrupted_processing(*, include_videos: bool = True) -> None:
    """
    Called once at server startup. Resumes interrupted or paused dictionary jobs,
    including missing or corrupt dictionary state, for both books and videos.
    """
    if not settings.dictionary_generation.enabled:
        return

    # TODO: Refactor
    try:
        for book_id in os.listdir(settings.paths.library):
            try:
                book_path = get_book_path(book_id)
            except ValueError:
                continue
            if not os.path.isdir(book_path):
                continue
            pkl_path = get_book_path(book_id, "book.pkl")
            if not os.path.exists(pkl_path):
                continue
            dict_path = get_book_dict_path(book_id)
            try:
                if not _needs_resume(dict_path):
                    continue
                book = _read_book(pkl_path)
                logger.info(f"Resuming interrupted dictionary for book {book_id}")
                schedule_book_dictionary_job(book_id, book, resume=True)
            except Exception:
                logger.exception(f"Could not resume dictionary for book {book_id}")
    except FileNotFoundError:
        pass
    if not include_videos:
        return

    try:
        for video_id in os.listdir(settings.paths.video_library):
            try:
                video_path = get_video_path(video_id)
            except ValueError:
                continue
            if not os.path.isdir(video_path):
                continue
            if not os.path.isfile(get_video_path(video_id, "subtitles.srt")):
                continue
            dict_path = get_video_dict_path(video_id)
            try:
                if not _needs_resume(dict_path):
                    continue
                logger.info(f"Resuming interrupted dictionary for video {video_id}")
                schedule_video_dictionary_job(video_id, resume=True)
            except Exception:
                logger.exception(f"Could not resume dictionary for video {video_id}")
    except FileNotFoundError:
        pass
