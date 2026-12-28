import asyncio
import logging
import os
import shutil
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from dotenv import load_dotenv

from core.logging_config import configure_logging

load_dotenv()
configure_logging()

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from books.book import (
    ALLOWED_BOOK_EXTENSIONS,
    BookValidationError,
    generate_book,
)
from books.library import (
    book_progress_percentage,
    clear_book_cache,
    load_book_cached,
    load_book_chapter_lengths,
    load_book_summary,
    load_progress,
    load_settings,
    save_progress,
    save_settings,
)
from core.characters import CHINESE_RE, normalize_radicals
from core.compression import conditional_dict_response, precompressed_response
from core.config import settings
from core.coverage import (
    library_result,
    manage_coverage_jobs,
    refresh_coverage,
    remember_created_word,
    request_library_sync,
)
from core.coverage import (
    router as coverage_router,
)
from core.dependencies import postprocessor, templates
from core.known_words import load_local_vocabulary
from core.known_words import router as known_words_router
from core.middleware import (
    AuthMiddleware,
    PlaybackGZipMiddleware,
    password_matches,
    session_seconds_left,
    set_session_cookie,
)
from core.paths import (
    TrackId,
    get_book_dict_path,
    get_book_path,
    get_book_progress_path,
    unique_temp_path,
)
from core.status import build_status
from integrations.anki import (
    add_anki_note,
    anki_sentence,
    call_anki_async,
    ensure_anki_available,
    get_anki_word_sets,
    get_tagged_card_counts_async,
    validate_anki_configuration,
)
from integrations.llm_processor import (
    cancel_book_dictionary_job,
    load_book_dict_with_etag,
    resume_interrupted_processing,
    schedule_book_dictionary_job,
    schedule_book_dictionary_retry,
    schedule_video_dictionary_retry,
)
from videos import video_router
from videos.playback_audio import manage_audio_streams
from videos.video import manage_media_processes

logger = logging.getLogger(__name__)

SYSTEM_EXECUTABLES = {
    "ffmpeg": ("-version",),
    "ffprobe": ("-version",),
}


def validate_system_dependencies() -> None:
    required_executables = set()
    if settings.video.enabled:
        required_executables.update(SYSTEM_EXECUTABLES)
    if settings.postprocessing.audio.enabled:
        required_executables.add("ffmpeg")

    errors = []
    for executable in SYSTEM_EXECUTABLES:
        if executable not in required_executables:
            continue

        version_args = SYSTEM_EXECUTABLES[executable]
        executable_path = shutil.which(executable)
        if executable_path is None:
            errors.append(f"{executable} was not found on PATH")
            continue

        try:
            subprocess.run(
                [executable_path, *version_args],
                check=True,
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as error:
            errors.append(f"{executable} could not be executed: {error}")

    if errors:
        formatted_errors = "\n".join(f"- {error}" for error in errors)
        raise RuntimeError(
            "Required system dependencies are unavailable:\n"
            f"{formatted_errors}\n"
            "Install the missing dependencies or disable the features that use "
            "them in config.toml."
        )


def validate_runtime_requirements() -> None:
    missing_keys = []
    if (
        settings.postprocessing.text.enabled
        and not os.environ.get("POSTPROCESSING_API_KEY", "").strip()
    ):
        missing_keys.append("POSTPROCESSING_API_KEY for postprocessing.text")
    if (
        settings.dictionary_generation.enabled
        and not os.environ.get("DICTIONARY_GENERATION_API_KEY", "").strip()
    ):
        missing_keys.append("DICTIONARY_GENERATION_API_KEY for dictionary_generation")
    if (
        settings.postprocessing.audio.enabled
        and not os.environ.get("ELEVENLABS_API_KEY", "").strip()
    ):
        missing_keys.append("ELEVENLABS_API_KEY for postprocessing.audio")

    if missing_keys:
        raise RuntimeError(
            "Missing required API configuration: " + ", ".join(missing_keys)
        )

    validate_system_dependencies()

    if settings.anki.enabled:
        ensure_anki_available()
        validate_anki_configuration()


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_runtime_requirements()
    if not settings.server.authentication:
        logger.warning(
            "Authentication is disabled. Anyone who can reach Mogao has full access."
        )
    elif not settings.server.secure_cookies:
        logger.warning(
            "server.secure_cookies is false. Browsers can send session cookies "
            "over unencrypted HTTP. Use this only on a trusted local network."
        )
    if settings.postprocessing.audio.enabled:
        postprocessor.initialize_clients()
    if settings.postprocessing.text.enabled or settings.postprocessing.audio.enabled:
        asyncio.create_task(postprocessor.check_and_process())
    if settings.dictionary_generation.enabled:
        asyncio.create_task(
            resume_interrupted_processing(include_videos=settings.video.enabled)
        )
    if settings.video.enabled:
        asyncio.create_task(video_router.cleanup_processing_jobs())
    # Uvicorn drains background jobs before lifespan teardown, so their detached
    # processes must also be stopped directly when a shutdown signal arrives.
    with manage_media_processes(), manage_audio_streams():
        async with manage_coverage_jobs():
            yield


app = FastAPI(lifespan=lifespan)
app.add_middleware(PlaybackGZipMiddleware, minimum_size=1000)
app.add_middleware(AuthMiddleware)
app.include_router(coverage_router)
app.include_router(known_words_router)
app.mount("/static", StaticFiles(directory="static"), name="static")
if settings.video.enabled:
    app.mount(
        video_router.router.prefix + "/static",
        StaticFiles(directory="static"),
        name="static",
    )
    app.include_router(video_router.router)


BROWSER_DICTIONARY = Path(__file__).with_name("static") / "dict.bin.gz"


def dictionary_url() -> str:
    return f"/api/dictionary?v={BROWSER_DICTIONARY.stat().st_mtime_ns}"


templates.env.globals["dictionary_url"] = dictionary_url


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    destination = request.query_params.get("next", "/")
    if (
        not destination.startswith("/")
        or destination.startswith("//")
        or "\\" in destination
        or not destination.isprintable()
    ):
        destination = "/"
    if not settings.server.authentication or session_seconds_left(request) > 0:
        return RedirectResponse(destination, status_code=303)
    return templates.TemplateResponse(
        request,
        "login.html",
        {"secure_cookies": settings.server.secure_cookies, "destination": destination},
        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"},
    )


@app.post("/login")
def login(password: Annotated[str, Form()] = ""):
    if not settings.server.authentication:
        raise HTTPException(status_code=404)
    if not password_matches(password):
        raise HTTPException(status_code=401, detail="Incorrect password")
    response = Response(status_code=204)
    set_session_cookie(response)
    return response


@app.get("/api/dictionary")
def browser_dictionary(request: Request, v: str):
    with BROWSER_DICTIONARY.open("rb") as file:
        # A rebuild between rendering the page and fetching its dictionary
        # must not cache the replacement under the old URL.
        current = v == str(os.fstat(file.fileno()).st_mtime_ns)
        return precompressed_response(
            request, file.read(), "application/octet-stream", current=current
        )


class ProgressRequest(BaseModel):
    book_id: UUID
    chapter_index: int
    scroll_percentage: float


@app.post("/api/save-progress")
async def save_progress_api(data: ProgressRequest):
    save_progress(str(data.book_id), data.chapter_index, data.scroll_percentage)
    return {"status": "ok"}


SEG_MODES = ("i1", "all", "off")


class SaveSortRequest(BaseModel):
    sort_order: str


@app.post("/api/save-sort")
async def save_sort_api(data: SaveSortRequest):
    current_settings = load_settings()
    current_settings["sort_order"] = data.sort_order
    save_settings(current_settings)
    return {"status": "ok"}


class SaveSegModeRequest(BaseModel):
    seg_mode: Literal["i1", "all", "off"]


@app.post("/api/save-seg-mode")
async def save_seg_mode_api(data: SaveSegModeRequest):
    current_settings = load_settings()
    current_settings["seg_mode"] = data.seg_mode
    save_settings(current_settings)
    return {"status": "ok"}


@app.get("/api/book-dict/{book_id}", response_class=JSONResponse)
async def get_book_dict_api(request: Request, book_id: UUID):
    book_id_string = str(book_id)
    return await conditional_dict_response(
        request,
        get_book_dict_path(book_id_string),
        lambda: load_book_dict_with_etag(book_id_string),
    )


class NewCardRequest(BaseModel):
    book_id: UUID
    word: str
    pinyin: str
    sentence: str
    definitions: str
    language: str | None = None
    replace_suspended: bool = False


@app.post("/api/new-card")
async def create_new_anki_card(data: NewCardRequest):
    if not settings.anki.enabled:
        raise HTTPException(status_code=503, detail="Anki integration is disabled")

    word = normalize_radicals(data.word)
    tags = [settings.anki.tags.app, f"{settings.anki.tags.app}-{data.book_id}"]
    if settings.postprocessing.text.enabled:
        tags.append(settings.anki.tags.needs_processing)
    if settings.postprocessing.audio.enabled:
        tags.append(settings.anki.tags.needs_audio)

    note = {
        "deckName": settings.anki.deck,
        "modelName": settings.anki.model,
        "fields": {
            settings.anki.fields.word: word,
            settings.anki.fields.pinyin: data.pinyin,
            settings.anki.fields.sentence: anki_sentence(
                data.sentence, word, data.language
            ),
            settings.anki.fields.meaning: data.definitions,
        },
        "tags": tags,
    }
    await add_anki_note(note, replace_suspended=data.replace_suspended)
    remember_created_word(word)
    if settings.postprocessing.text.enabled or settings.postprocessing.audio.enabled:
        asyncio.create_task(postprocessor.check_and_process())
    try:
        await call_anki_async("sync")
    except RuntimeError:
        logger.exception("Anki note was created, but synchronization failed")
    return {"status": "ok"}


def _book_progress_snapshot(book_id: str) -> tuple[float, int]:
    progress_path = get_book_progress_path(book_id)
    if not os.path.exists(progress_path):
        return 0, 0
    last_read_time = os.path.getmtime(progress_path)
    chapter_lengths = load_book_chapter_lengths(book_id)
    if not chapter_lengths:
        return last_read_time, 0
    progress_percentage = book_progress_percentage(
        chapter_lengths, load_progress(book_id)
    )
    return last_read_time, progress_percentage


@app.get("/api/progress", response_class=JSONResponse)
async def get_books_progress_api():
    progress_by_id = {}
    if os.path.exists(settings.paths.library):
        for item in os.listdir(settings.paths.library):
            try:
                book_path = get_book_path(item)
            except ValueError:
                continue
            if not os.path.isdir(book_path):
                continue
            last_read_time, progress_percentage = _book_progress_snapshot(item)
            progress_by_id[item] = {
                "progress_percentage": progress_percentage,
                "last_time": last_read_time,
            }
    return JSONResponse(progress_by_id, headers={"Cache-Control": "no-store"})


def _load_library_books() -> list[dict]:
    books = []
    if not os.path.exists(settings.paths.library):
        return books

    for item in os.listdir(settings.paths.library):
        try:
            book_path = get_book_path(item)
        except ValueError:
            continue
        if not os.path.isdir(book_path):
            continue

        book = load_book_summary(item)
        if not book:
            continue

        last_read_time, progress_percentage = _book_progress_snapshot(item)

        cover_image = os.path.basename(book.cover_image or "")
        cover_path = get_book_path(item, "images", cover_image)
        cover_url = (
            f"/read/{item}/images/{cover_image}"
            if cover_image and os.path.isfile(cover_path)
            else None
        )

        language = book.display_language
        books.append(
            {
                "id": item,
                "title": book.title,
                "language": language,
                "title_language": book.title_language,
                "authors": [
                    (name, language if CHINESE_RE.search(name) else None)
                    for name in book.authors
                ],
                "chapters": book.chapter_count,
                "character_count": book.character_count,
                "tagged_cards_count": 0,
                "cover_url": cover_url,
                "cover_palette": int(UUID(item)) % 12,
                "processed_at": book.processed_at,
                "last_read_time": last_read_time,
                "progress_percentage": progress_percentage,
            }
        )
    return books


@app.get("/", response_class=HTMLResponse)
async def library_view(request: Request):
    """Lists all available processed books."""
    books = await asyncio.to_thread(_load_library_books)

    if settings.anki.enabled and books:
        card_counts = await get_tagged_card_counts_async(
            [item["id"] for item in books]
        )
        for item in books:
            item["tagged_cards_count"] = card_counts.get(item["id"], 0)

    coverage = (
        await asyncio.to_thread(library_result, "books")
        if settings.anki.enabled
        else None
    )
    for item in books:
        score = coverage["items"].get(item["id"], {}) if coverage else {}
        item["coverage"] = score.get("coverage")
        item["coverage_revision"] = score.get("revision", "")

    preferences = load_settings()
    current_sort = preferences.get("sort_order", "title")
    if not settings.anki.enabled and current_sort in {"coverage", "coverage_rev"}:
        current_sort = "title"
    request_library_sync()
    return templates.TemplateResponse(
        request,
        "library.html",
        {
            "request": request,
            "books": books,
            "coverage": coverage,
            "current_sort": current_sort,
            "video_enabled": settings.video.enabled,
            "anki_enabled": settings.anki.enabled,
        },
    )


@app.get("/known-words", response_class=HTMLResponse)
async def known_words_view(request: Request):
    if not settings.anki.enabled:
        raise HTTPException(404, "Known words are disabled")
    return templates.TemplateResponse(
        request,
        "known_words.html",
        {
            "request": request,
            "local_vocabulary": load_local_vocabulary(),
            "video_enabled": settings.video.enabled,
            "anki_enabled": True,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/status", response_class=HTMLResponse)
async def status_view(request: Request):
    return templates.TemplateResponse(
        request,
        "status.html",
        {
            "request": request,
            "status": await asyncio.to_thread(
                build_status, postprocessor, video_router.snapshot_processing_jobs()
            ),
            "video_enabled": settings.video.enabled,
            "anki_enabled": settings.anki.enabled,
        },
    )


@app.get("/status/content", response_class=HTMLResponse)
async def status_content(request: Request):
    return templates.TemplateResponse(
        request,
        "status_content.html",
        {
            "request": request,
            "status": await asyncio.to_thread(
                build_status, postprocessor, video_router.snapshot_processing_jobs()
            ),
        },
    )


def _status_action_response(request: Request) -> Response:
    if request.headers.get("X-Requested-With") == "status-page":
        return Response(status_code=204)
    return RedirectResponse(url="/status", status_code=303)


async def _run_postprocessing_from_status() -> None:
    try:
        await postprocessor.check_and_process(force=True)
    except Exception:
        logger.exception("Postprocessing requested from the status page failed")


@app.post("/status/postprocessing/run")
async def run_postprocessing_now(request: Request):
    postprocessing_enabled = settings.anki.enabled and (
        settings.postprocessing.text.enabled or settings.postprocessing.audio.enabled
    )
    if not postprocessing_enabled:
        logger.warning(
            "Postprocessing request from the status page was rejected because "
            "postprocessing is disabled"
        )
        raise HTTPException(status_code=409, detail="Postprocessing is disabled")

    asyncio.create_task(_run_postprocessing_from_status())
    return _status_action_response(request)


@app.post("/status/dictionaries/books/{item_id}/retry")
async def retry_book_dictionary_job(request: Request, item_id: UUID):
    if not settings.dictionary_generation.enabled:
        raise HTTPException(status_code=409, detail="Dictionary generation is disabled")

    try:
        retry_scheduled = schedule_book_dictionary_retry(str(item_id))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Book not found")
    if not retry_scheduled:
        raise HTTPException(status_code=409, detail="Dictionary job is not retryable")
    return _status_action_response(request)


@app.post("/status/dictionaries/videos/{item_id}/retry")
async def retry_video_dictionary_job(request: Request, item_id: TrackId):
    if not settings.dictionary_generation.enabled:
        raise HTTPException(status_code=409, detail="Dictionary generation is disabled")

    try:
        retry_scheduled = schedule_video_dictionary_retry(str(item_id))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Video or subtitles not found")
    if not retry_scheduled:
        raise HTTPException(status_code=409, detail="Dictionary job is not retryable")
    return _status_action_response(request)


def _copy_upload_to_path(source, destination: Path) -> None:
    """Copy an uploaded file stream to destination."""
    with open(destination, "wb") as buffer:
        shutil.copyfileobj(source, buffer)


@app.post("/upload")
async def upload_book(files: list[UploadFile] = File(...)):
    """
    Handles book uploads (.epub, .md, .markdown, .txt, .html, .htm).
    Copies to temp, processes with generate_book, clears temp, refreshes library.
    """
    allowed_display = ", ".join(ALLOWED_BOOK_EXTENSIONS)

    for file in files:
        safe_filename = os.path.basename(file.filename or "")
        extension = Path(safe_filename).suffix.lower()
        if not safe_filename or extension not in ALLOWED_BOOK_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file type. Supported formats: {allowed_display}",
            )

        temp_filename = unique_temp_path(extension)
        try:
            await asyncio.to_thread(_copy_upload_to_path, file.file, temp_filename)

            book = await asyncio.to_thread(
                generate_book,
                temp_filename,
                settings.paths.library,
                original_filename=safe_filename,
            )
            clear_book_cache()

            book_id = str(book.metadata.generate_key())
            if settings.dictionary_generation.enabled:
                schedule_book_dictionary_job(book_id, book)
            else:
                asyncio.create_task(refresh_coverage("books", book_id))

        except HTTPException:
            raise
        except BookValidationError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except Exception:
            logger.exception("Error processing book %s", safe_filename)
            raise HTTPException(status_code=500, detail="Failed to process book")
        finally:
            await file.close()
            if os.path.exists(temp_filename):
                os.remove(temp_filename)

    return RedirectResponse(url="/", status_code=303)


@app.post("/delete/{book_id}")
async def delete_book(book_id: UUID):
    """
    Deletes a book folder and refreshes the cache.
    """
    book_id_string = str(book_id)
    book_path = get_book_path(book_id)

    if os.path.exists(book_path):
        try:
            cancel_book_dictionary_job(book_id_string)
            shutil.rmtree(book_path)
            clear_book_cache()
        except Exception:
            logger.exception(f"Error deleting book {book_id_string}")
            raise HTTPException(status_code=500, detail="Failed to delete book")
    else:
        raise HTTPException(status_code=404, detail="Book not found")

    return RedirectResponse(url="/", status_code=303)


@app.get("/read/latest", response_class=HTMLResponse)
async def redirect_to_latest_book():
    """Resume the book with the most recently saved reading progress."""
    candidates = []
    if settings.paths.library.is_dir():
        for item in os.listdir(settings.paths.library):
            try:
                progress_path = get_book_progress_path(item)
                if progress_path.is_file():
                    candidates.append((progress_path.stat().st_mtime_ns, item))
            except (ValueError, OSError):
                continue

    for _, book_id in sorted(candidates, reverse=True):
        summary = await asyncio.to_thread(load_book_summary, book_id)
        if summary and summary.chapter_count > 0:
            return await redirect_to_last_read(UUID(book_id))

    return RedirectResponse(url="/", status_code=303)


@app.get("/read/{book_id}", response_class=HTMLResponse)
async def redirect_to_last_read(book_id: UUID):
    """Helper to go to the last read chapter."""
    book_id_string = str(book_id)
    progress = load_progress(book_id_string)
    last_chapter_index = progress.get("chapter_index", 0)
    return RedirectResponse(url=f"/read/{book_id_string}/{last_chapter_index}")


@app.get("/read/{book_id}/{chapter_index}", response_class=HTMLResponse)
async def read_chapter(request: Request, book_id: UUID, chapter_index: int):
    """The main reader interface."""
    book_id_string = str(book_id)
    book = await asyncio.to_thread(load_book_cached, book_id_string)
    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    if chapter_index < 0 or chapter_index >= len(book.spine):
        raise HTTPException(status_code=404, detail="Chapter not found")

    progress = load_progress(book_id_string)
    saved_chapter = progress.get("chapter_index", -1)
    initial_scroll_percentage = 0.0
    if saved_chapter == chapter_index:
        initial_scroll_percentage = progress.get("scroll_percentage", 0.0)

    current_chapter = book.spine[chapter_index]
    language = book.metadata.display_language
    prev_idx = chapter_index - 1 if chapter_index > 0 else None
    next_idx = chapter_index + 1 if chapter_index < len(book.spine) - 1 else None
    active_words = set()
    suspended_words = set()
    known_words = set()
    if settings.anki.enabled:
        active_words, suspended_words, known_words = await asyncio.to_thread(
            get_anki_word_sets
        )

    preferences = load_settings()
    seg_mode = preferences.get("seg_mode", "i1")
    if seg_mode not in SEG_MODES:
        seg_mode = "i1"

    return templates.TemplateResponse(
        request,
        "reader.html",
        {
            "request": request,
            "book": book,
            "current_chapter": current_chapter,
            "chapter_language": current_chapter.language or language,
            "language": language,
            "title_language": book.metadata.title_language,
            "chapter_index": chapter_index,
            "book_id": book_id_string,
            "prev_idx": prev_idx,
            "next_idx": next_idx,
            "initial_scroll_percentage": initial_scroll_percentage,
            "seg_mode": seg_mode,
            "active_words": list(active_words),
            "suspended_words": list(suspended_words),
            "known_words": list(known_words),
            "local_vocabulary": load_local_vocabulary()
            if settings.anki.enabled
            else {"words": {}, "revision": 0},
            "anki_enabled": settings.anki.enabled,
        },
    )


@app.get("/read/{book_id}/images/{image_name}")
async def serve_image(book_id: UUID, image_name: str):
    """
    Serves images specifically for a book.
    The HTML contains <img src="images/pic.jpg">.
    The browser resolves this to /read/{book_id}/images/pic.jpg.
    """
    safe_image_name = os.path.basename(image_name)
    img_path = get_book_path(book_id, "images", safe_image_name)

    if not os.path.exists(img_path):
        raise HTTPException(status_code=404, detail="Image not found")

    return FileResponse(img_path, headers={"Content-Security-Policy": "sandbox"})


if __name__ == "__main__":
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="Run the Mogao server")
    parser.add_argument(
        "--port", type=int, default=8123, help="Port to listen on (default: 8123)"
    )
    parser.add_argument(
        "--host", default="127.0.0.1", help="Host to listen on (default: 127.0.0.1)"
    )
    args = parser.parse_args()

    uvicorn.run(app, host=args.host, port=args.port, log_config=None)
