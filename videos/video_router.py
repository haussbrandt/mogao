import asyncio
import hashlib
import json
import logging
import os
import pickle
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal
from uuid import UUID

import charset_normalizer
from fastapi import APIRouter, BackgroundTasks, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import AnyHttpUrl, BaseModel, field_validator

from core.characters import count_chinese_characters, normalize_radicals
from core.compression import conditional_dict_response
from core.config import settings
from core.coverage import (
    DETAIL_FILENAME,
    VOCABULARY_STATS_FILENAME,
    library_result,
    refresh_coverage,
    remember_created_word,
    request_library_sync,
    vocabulary_changed,
)
from core.dependencies import postprocessor, templates
from core.known_words import load_local_vocabulary
from core.language import (
    chinese_tag,
    display_language,
    script_hint,
    script_sublangs,
    title_language,
)
from core.paths import (
    SCRIPTS,
    Script,
    TrackId,
    get_video_dict_path,
    get_video_path,
    get_video_progress_path,
    subtitle_path,
    track_filename,
    track_id,
    unique_temp_path,
    video_tracks,
)
from integrations.anki import (
    add_anki_note,
    anki_sentence,
    call_anki_async,
    get_anki_word_sets,
    get_tagged_card_counts_async,
)
from integrations.llm_processor import (
    cancel_video_dictionary_job,
    load_video_dict_with_etag,
    schedule_video_dictionary_job,
)
from videos.playback import RATES, remove_video_cache
from videos.playback import router as playback_router
from videos.video import (
    TRANSCODE_TIMEOUT_SECONDS,
    Video,
    cut_audio,
    generate_video,
    run_media_command,
    take_screenshot,
)
from videos.video_library import (
    load_video_cached,
    load_video_progress,
    load_video_settings,
    save_video_progress,
    save_video_settings,
    video_progress_percentage,
)

logger = logging.getLogger(__name__)

VIDEO_BASE_PATH = "/video"

router = APIRouter(prefix=VIDEO_BASE_PATH)
router.include_router(playback_router)

ALLOWED_VIDEO_EXTENSIONS = tuple(
    ".mp4 .m4v .mkv .mov .avi .webm .flv .f4v .wmv .asf "
    ".mpg .mpeg .ts .m2ts .mts .vob .ogv .ogg .3gp .3g2 .rm .rmvb .mxf .wtv".split()
)
ALLOWED_SUBTITLE_EXTENSIONS = (".srt", ".vtt", ".ass", ".ssa", ".sbv")
TEXT_SUBTITLE_CODECS = set(
    "ass ssa subrip srt webvtt mov_text text eia_608 microdvd "
    "subviewer subviewer1 sami realtext jacosub mpl2 pjs stl vplayer".split()
)
SIMPLIFIED_ENCODINGS = {"gb18030", "gbk", "gb2312"}
TRADITIONAL_ENCODINGS = {"big5", "big5hkscs", "cp950"}
CHINESE_ENCODINGS = SIMPLIFIED_ENCODINGS | TRADITIONAL_ENCODINGS
CHUNK_UPLOAD_PATH = "video_uploads"
CHUNK_SIZE = 50 * 1024 * 1024
PROCESSING_JOB_RETENTION_SECONDS = 60 * 60
MAX_DOWNLOAD_HEIGHT = 1080
DOWNLOAD_TIMEOUT_SECONDS = 60 * 60
DOWNLOAD_INFO_TIMEOUT_SECONDS = 60
SUBTITLE_DOWNLOAD_TIMEOUT_SECONDS = 5 * 60
ACTIVE_VIDEO_JOB_STATUSES = {"queued", "downloading", "processing"}
processing_jobs: dict[UUID, dict] = {}
processing_jobs_lock = threading.RLock()
active_subtitle_retries: set[UUID] = set()


@dataclass(frozen=True)
class DownloadMetadata:
    title: str
    source_identity: tuple[str, str]
    resolved_url: str


def format_video_duration(duration: float) -> str:
    total_seconds = max(0, round(duration))
    hours, remainder = divmod(total_seconds, 60 * 60)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02}:{seconds:02}"
    return f"{minutes}:{seconds:02}"


def validate_video_filename(filename: str) -> tuple[str, str]:
    safe_filename = os.path.basename(filename)
    extension = os.path.splitext(safe_filename)[1].lower()
    if not safe_filename or extension not in ALLOWED_VIDEO_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Only video files are allowed: {ALLOWED_VIDEO_EXTENSIONS}",
        )
    return safe_filename, extension


def chunk_upload_dir(upload_id: UUID) -> str:
    return os.path.join(CHUNK_UPLOAD_PATH, str(upload_id))


def load_chunk_upload(upload_id: UUID) -> tuple[str, dict]:
    upload_dir = chunk_upload_dir(upload_id)
    metadata_path = os.path.join(upload_dir, "metadata.json")
    try:
        with open(metadata_path) as metadata_file:
            return upload_dir, json.load(metadata_file)
    except (FileNotFoundError, json.JSONDecodeError):
        raise HTTPException(status_code=404, detail="Upload not found")


def prune_processing_jobs():
    cutoff = time.time() - PROCESSING_JOB_RETENTION_SECONDS
    with processing_jobs_lock:
        expired = [
            upload_id
            for upload_id, job in processing_jobs.items()
            if job["status"] in ("complete", "failed")
            and job.get("finished_at", 0) < cutoff
        ]
        for upload_id in expired:
            processing_jobs.pop(upload_id, None)


async def cleanup_processing_jobs():
    while True:
        await asyncio.sleep(60)
        prune_processing_jobs()


def write_processing_status(upload_id: UUID, status: str, **details):
    prune_processing_jobs()
    job = {"status": status, **details}
    if status in ("complete", "failed"):
        job["finished_at"] = time.time()
    with processing_jobs_lock:
        processing_jobs[upload_id] = job


def snapshot_processing_jobs() -> dict[UUID, dict]:
    prune_processing_jobs()
    with processing_jobs_lock:
        return {
            processing_id: job.copy() for processing_id, job in processing_jobs.items()
        }


def _find_video_by_source_identity(
    source_identity: tuple[str, str],
) -> tuple[str, Video] | None:
    if not settings.paths.video_library.is_dir():
        return None

    for item in settings.paths.video_library.iterdir():
        if not item.is_dir():
            continue
        try:
            UUID(item.name)
        except ValueError:
            continue
        video = load_video_cached(item.name)
        if video and getattr(video, "source_identity", None) == source_identity:
            return item.name, video
    return None


def register_download_job(
    processing_id: UUID, metadata: DownloadMetadata
) -> tuple[str, str] | None:
    """Reserve a source identity, returning conflict kind and title if taken."""
    prune_processing_jobs()
    with processing_jobs_lock:
        failed_attempts = []
        for job_id, job in processing_jobs.items():
            if job.get("source_identity") != metadata.source_identity:
                continue
            if job.get("status") in ACTIVE_VIDEO_JOB_STATUSES:
                return "active", str(job.get("title") or metadata.title)
            if job.get("status") == "failed":
                failed_attempts.append(job_id)

        existing = _find_video_by_source_identity(metadata.source_identity)
        if existing is not None:
            _, video = existing
            return "library", video.metadata.title

        for job_id in failed_attempts:
            processing_jobs.pop(job_id, None)
        processing_jobs[processing_id] = {
            "status": "queued",
            "title": metadata.title,
            "source_identity": metadata.source_identity,
        }
    return None


async def _schedule_subtitle_jobs(tracks: list[str]) -> None:
    for key in tracks:
        if settings.dictionary_generation.enabled:
            schedule_video_dictionary_job(key)
        else:
            await refresh_coverage("videos", key)


def _import_uploaded_video(
    path: str | os.PathLike[str], original_filename: str
) -> tuple[str, list[str]]:
    source_path = Path(path)
    with tempfile.TemporaryDirectory(
        prefix="embedded-subs-", dir=unique_temp_path("").parent
    ) as subtitle_dir:
        try:
            selected = extract_embedded_subtitles(source_path, Path(subtitle_dir))
        except Exception:
            logger.warning(
                "Embedded subtitle extraction failed for %s",
                original_filename,
                exc_info=True,
            )
            selected = {}
        _, output_dir = generate_video(source_path, original_filename)
        try:
            tracks = install_downloaded_subtitles(output_dir, selected, None)
        except Exception:
            logger.exception(
                "Failed to install embedded subtitles for %s", original_filename
            )
            tracks = []
    load_video_cached.cache_clear()
    return output_dir.name, tracks


async def process_chunked_video(path: str, original_filename: str, upload_id: UUID):
    try:
        video_id, tracks = await asyncio.to_thread(
            _import_uploaded_video, path, original_filename
        )
        write_processing_status(
            upload_id,
            "complete",
            title=original_filename,
            video_id=video_id,
        )
    except Exception as error:
        logger.exception("Video processing failed for %s", original_filename)
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.exception(
                "Failed to remove temporary upload for %s", original_filename
            )
        write_processing_status(
            upload_id, "failed", title=original_filename, detail=str(error)
        )
        return

    await _schedule_subtitle_jobs(tracks)


class NewCardFromVideoRequest(BaseModel):
    book_id: UUID  # FIXME: leftover from copying
    word: str
    pinyin: str
    sentence: str
    definitions: str
    language: str | None = None
    replace_suspended: bool = False
    start: float
    end: float


@router.post("/api/new-card-from-video")
async def create_new_anki_card_from_video(data: NewCardFromVideoRequest):
    if not settings.anki.enabled:
        raise HTTPException(status_code=503, detail="Anki integration is disabled")

    video_id_string = str(data.book_id)
    audio_path = cut_audio(video_id_string, data.start, data.end)
    screenshot_path = take_screenshot(video_id_string, data.start)
    audio_path_string = str(audio_path)
    screenshot_path_string = str(screenshot_path)
    word = normalize_radicals(data.word)
    tags = [settings.anki.tags.app, f"{settings.anki.tags.app}-{video_id_string}"]
    if settings.postprocessing.text.enabled:
        tags.append(settings.anki.tags.needs_processing)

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
        "audio": [
            {
                "path": audio_path_string,
                "filename": audio_path_string,
                "fields": [settings.anki.fields.sentence_audio],
            },
        ],
        "picture": [
            {
                "path": screenshot_path_string,
                "filename": screenshot_path_string,
                "fields": [settings.anki.fields.sentence_image],
            }
        ],
        "tags": tags,
    }
    try:
        await add_anki_note(note, replace_suspended=data.replace_suspended)
        remember_created_word(word)
        if settings.postprocessing.text.enabled:
            asyncio.create_task(postprocessor.check_and_process())
        try:
            await call_anki_async("sync")
        except RuntimeError:
            logger.exception("Anki note was created, but synchronization failed")
    finally:
        for path in (audio_path, screenshot_path):
            try:
                os.remove(path)
            except OSError:
                logger.exception("Failed to remove temporary video media %s", path)
    return {"status": "ok"}


async def process_uploaded_video(path, original_filename):
    try:
        _, tracks = await asyncio.to_thread(
            _import_uploaded_video, path, original_filename
        )
    except Exception:
        logger.exception("Video processing failed for %s", original_filename)
        return
    finally:
        if os.path.exists(path):
            os.remove(path)

    await _schedule_subtitle_jobs(tracks)


@router.post("/upload")
async def upload_video(
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
):
    """
    Handles video upload.
    Saves to temp, processes with generate_video, clears temp, refreshes library.
    """
    for file in files:
        original_filename, extension = validate_video_filename(file.filename or "")
        temp_filename = unique_temp_path(extension)
        try:
            with open(temp_filename, "wb") as buffer:
                shutil.copyfileobj(file.file, buffer)
        except Exception:
            logger.exception(f"Error saving uploaded video {original_filename}")
            raise HTTPException(status_code=500, detail="Failed to process video")
        background_tasks.add_task(
            process_uploaded_video, temp_filename, original_filename
        )

    load_video_cached.cache_clear()
    return RedirectResponse(url=f"{VIDEO_BASE_PATH}/", status_code=303)


class StartChunkUploadRequest(BaseModel):
    filename: str
    size: int


@router.post("/upload-chunks/start")
async def start_chunk_upload(data: StartChunkUploadRequest):
    filename, extension = validate_video_filename(data.filename)
    if data.size <= 0:
        raise HTTPException(status_code=400, detail="Video file is empty")

    upload_id = uuid.uuid4()
    upload_dir = chunk_upload_dir(upload_id)
    os.makedirs(upload_dir, exist_ok=False)
    metadata = {
        "filename": filename,
        "extension": extension,
        "size": data.size,
        "chunk_size": CHUNK_SIZE,
        "total_chunks": (data.size + CHUNK_SIZE - 1) // CHUNK_SIZE,
    }
    with open(os.path.join(upload_dir, "metadata.json"), "w") as metadata_file:
        json.dump(metadata, metadata_file)
    with open(os.path.join(upload_dir, "assembled"), "wb"):
        pass

    return {
        "upload_id": str(upload_id),
        "chunk_size": CHUNK_SIZE,
        "total_chunks": metadata["total_chunks"],
    }


@router.put("/upload-chunks/{upload_id}/{chunk_index}")
async def upload_video_chunk(upload_id: UUID, chunk_index: int, request: Request):
    upload_dir, metadata = load_chunk_upload(upload_id)
    total_chunks = metadata["total_chunks"]
    if chunk_index < 0 or chunk_index >= total_chunks:
        raise HTTPException(status_code=400, detail="Invalid chunk index")

    expected_size = min(
        metadata["chunk_size"],
        metadata["size"] - chunk_index * metadata["chunk_size"],
    )
    expected_offset = chunk_index * metadata["chunk_size"]
    assembled_path = os.path.join(upload_dir, "assembled")
    assembled_size = os.path.getsize(assembled_path)
    if assembled_size == expected_offset + expected_size:
        return {"status": "already_uploaded"}
    if assembled_size != expected_offset:
        raise HTTPException(status_code=409, detail="Chunks must be uploaded in order")

    partial_path = os.path.join(upload_dir, "chunk.partial")
    bytes_written = 0
    try:
        with open(partial_path, "wb") as chunk_file:
            async for data in request.stream():
                bytes_written += len(data)
                if bytes_written > expected_size:
                    raise HTTPException(status_code=400, detail="Chunk is too large")
                chunk_file.write(data)

        if bytes_written != expected_size:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid chunk size: expected {expected_size}, got {bytes_written}",
            )
        with open(assembled_path, "ab") as assembled_file:
            with open(partial_path, "rb") as chunk_file:
                shutil.copyfileobj(chunk_file, assembled_file)
    finally:
        if os.path.exists(partial_path):
            os.remove(partial_path)

    return {"status": "uploaded"}


@router.post("/upload-chunks/{upload_id}/complete")
async def complete_chunk_upload(upload_id: UUID, background_tasks: BackgroundTasks):
    upload_dir, metadata = load_chunk_upload(upload_id)
    assembled_path = os.path.join(upload_dir, "assembled")

    try:
        if os.path.getsize(assembled_path) != metadata["size"]:
            raise HTTPException(status_code=409, detail="Upload is incomplete")

        temp_filename = unique_temp_path(metadata["extension"])
        shutil.move(assembled_path, temp_filename)
    except HTTPException:
        if os.path.exists(assembled_path):
            os.remove(assembled_path)
        raise
    except Exception:
        if os.path.exists(assembled_path):
            os.remove(assembled_path)
        logger.exception(f"Error assembling chunked video upload {upload_id}")
        raise HTTPException(status_code=500, detail="Failed to assemble video upload")

    shutil.rmtree(upload_dir)
    write_processing_status(upload_id, "processing", title=metadata["filename"])
    background_tasks.add_task(
        process_chunked_video, temp_filename, metadata["filename"], upload_id
    )
    return {"status": "processing", "processing_id": str(upload_id)}


@router.get("/upload-chunks/{upload_id}/status")
async def chunk_upload_status(upload_id: UUID):
    prune_processing_jobs()
    with processing_jobs_lock:
        status = processing_jobs.get(upload_id)
        if status is None:
            raise HTTPException(status_code=404, detail="Processing job not found")
        result = status.copy()
        if status["status"] in ("complete", "failed"):
            processing_jobs.pop(upload_id, None)
    return result


@router.delete("/upload-chunks/{upload_id}")
async def cancel_chunk_upload(upload_id: UUID):
    upload_dir = chunk_upload_dir(upload_id)
    if os.path.exists(upload_dir):
        shutil.rmtree(upload_dir)
    return {"status": "cancelled"}


def _decode_subtitle_bytes(raw: bytes, script: Script | None = None) -> str:
    """Decode subtitle bytes, supporting UTF-8/16/32 and common Chinese encodings."""
    for boms, encoding in (
        ((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"), "utf-32"),
        ((b"\xff\xfe", b"\xfe\xff"), "utf-16"),
    ):
        if raw.startswith(boms):
            return raw.decode(encoding)
    if b"\x00" not in raw:
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    matches = list(charset_normalizer.from_bytes(raw))
    chinese_matches = [m for m in matches if m.encoding in CHINESE_ENCODINGS]
    if chinese_matches:
        preferred = (
            TRADITIONAL_ENCODINGS if script == "traditional" else SIMPLIFIED_ENCODINGS
        )
        # Break tied chaos/coherence scores using the target script.
        match = min(
            chinese_matches,
            key=lambda m: (m.chaos, -m.coherence, m.encoding not in preferred),
        )
    else:
        match = matches[0] if matches else None
    if match is None:
        raise ValueError("Could not decode subtitle file encoding") from None
    return str(match)


_INTERNAL_CUE_BLANK_LINE = re.compile(
    r"(?:\n[^\S\n]*)+\n(?!\d+\n\d{2}:\d{2}:\d{2},\d{3} --> )"
)


def _collapse_cue_blank_lines(path: Path) -> None:
    text = (
        path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    )
    stripped = text.strip()
    if not stripped:
        return
    normalized = _INTERNAL_CUE_BLANK_LINE.sub("\n", stripped) + "\n"
    if normalized != text:
        path.write_text(normalized, encoding="utf-8")


def _ffmpeg_to_srt(
    source: Path, destination: Path, stream_spec: str = "0:s:0", timeout: float = 30
) -> None:
    run_media_command(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-protocol_whitelist",
            "file",
            "-i",
            source,
            "-map",
            stream_spec,
            "-c:s",
            "text",
            "-f",
            "srt",
            destination,
        ],
        timeout=timeout,
    )
    _collapse_cue_blank_lines(destination)


def _stage_subtitles(
    source: BinaryIO,
    destination: Path,
    extension: str = ".srt",
    script: Script | None = None,
) -> int:
    """Normalize, convert, and validate uploaded subtitles off the event loop."""
    raw = source.read()
    uploaded = destination.with_name(f"upload{extension.lower()}")
    try:
        text = (
            _decode_subtitle_bytes(raw, script)
            .replace("\r\n", "\n")
            .replace("\r", "\n")
        )
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(
            status_code=400, detail="Could not decode subtitle file encoding"
        ) from None
    uploaded.write_text(text, encoding="utf-8")

    try:
        converted = _as_srt(uploaded)
        if uploaded.suffix == ".srt" and not _subtitle_characters(converted):
            converted = destination.with_name(f".{uuid.uuid4()}.srt")
            _ffmpeg_to_srt(uploaded, converted)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise HTTPException(
            status_code=400, detail="Could not convert subtitle file"
        ) from None

    os.replace(converted, destination)
    if not _subtitle_characters(destination):
        raise HTTPException(status_code=400, detail="No playable subtitle cues")
    return count_chinese_characters(destination.read_text(encoding="utf-8-sig"))


async def _change_subtitles(
    video_id: UUID,
    script: Script,
    source: BinaryIO | None = None,
    extension: str = ".srt",
) -> None:
    """Prepare uploads off-loop, then commit without yielding to dictionary jobs."""
    output_dir = get_video_path(video_id)
    key = track_id(video_id, script)
    subtitles_path = subtitle_path(key)
    metadata_path = get_video_path(video_id, "video.pkl")
    if not metadata_path.is_file():
        raise HTTPException(status_code=404, detail="Video not found")

    staging_dir = Path(tempfile.mkdtemp(prefix=".subtitles-", dir=output_dir))
    cleanup = True
    try:
        staged_subtitles = staging_dir / "new.srt"
        character_count = 0
        if source is not None:
            character_count = await asyncio.to_thread(
                _stage_subtitles, source, staged_subtitles, extension, script
            )

        # Re-read after staging: the video may have changed or been deleted.
        # Do not await between here and cancellation; checkpoints use this loop.
        with metadata_path.open("rb") as metadata_file:
            video: Video = pickle.load(metadata_file)
        video.set_subtitle_metadata(script, character_count)
        if source is not None and len(video_tracks(video_id).keys() | {script}) == len(
            SCRIPTS
        ):
            video.subtitle_retry_url = None
        staged_metadata = staging_dir / "new.pkl"
        with staged_metadata.open("wb") as metadata_file:
            pickle.dump(video, metadata_file)

        backups = []
        try:
            # Commit/rollback subtitles, their dictionary, and coverage together.
            for original in (
                subtitles_path,
                get_video_dict_path(key),
                output_dir / track_filename(key, VOCABULARY_STATS_FILENAME),
                output_dir / track_filename(key, DETAIL_FILENAME),
            ):
                backup = None
                if original.exists():
                    backup = staging_dir / original.name
                    os.replace(original, backup)
                backups.append((original, backup))
            if source is not None:
                os.replace(staged_subtitles, subtitles_path)
            # Commit metadata last so a failed update leaves it intact.
            os.replace(staged_metadata, metadata_path)
        except Exception:
            try:
                for original, backup in reversed(backups):
                    if backup is None:
                        original.unlink(missing_ok=True)
                    else:
                        os.replace(backup, original)
            except Exception:
                # These backups may be the only remaining originals.
                cleanup = False
                logger.exception(f"Subtitle rollback failed; backups in {staging_dir}")
            raise

        # Publish coverage changes only after the subtitle transaction commits.
        vocabulary_changed()
        cancel_video_dictionary_job(key)
        load_video_cached.cache_clear()
    except FileNotFoundError:
        if not metadata_path.is_file():
            raise HTTPException(status_code=404, detail="Video not found")
        raise
    finally:
        if cleanup:
            shutil.rmtree(staging_dir, ignore_errors=True)


@router.post("/upload-subtitles/{video_id}")
async def upload_subtitles(
    video_id: UUID, script: Script, file: UploadFile = File(...)
):
    """Replace subtitles and restart their dictionary generation."""
    extension = os.path.splitext(file.filename or "")[1].lower()
    if extension not in ALLOWED_SUBTITLE_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Only subtitle files are allowed: {ALLOWED_SUBTITLE_EXTENSIONS}",
        )
    try:
        await _change_subtitles(video_id, script, file.file, extension)
    except HTTPException:
        raise
    except Exception:
        logger.exception(f"Error processing subtitles for video {video_id}")
        raise HTTPException(status_code=500, detail="Failed to process subtitles")

    if settings.dictionary_generation.enabled:
        schedule_video_dictionary_job(track_id(video_id, script))
    else:
        asyncio.create_task(refresh_coverage("videos", track_id(video_id, script)))

    return {"status": "ok"}


@router.post("/remove-subtitles/{video_id}")
async def remove_subtitles(video_id: UUID, script: Script):
    try:
        await _change_subtitles(video_id, script)
    except HTTPException:
        raise
    except Exception:
        logger.exception(f"Failed to remove subtitles for video {video_id}")
        raise HTTPException(status_code=500, detail="Failed to remove subtitles")

    return {"status": "ok"}


def _subtitle_seconds(timestamp: str) -> float | None:
    timestamp = timestamp.strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?", timestamp):
        return None
    hours, minutes, seconds = timestamp.split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def _subtitle_characters(path: Path) -> str:
    text = path.read_text(encoding="utf-8-sig")
    cues = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.splitlines()
        if len(lines) < 3:
            continue
        times = lines[1].split(" --> ")
        if len(times) != 2:
            continue
        start, end = map(_subtitle_seconds, times)
        if start is None or end is None or start >= end:
            continue
        cues.extend(lines[2:])
    return re.sub(r"<[^>]+>|\s+", "", "".join(cues))


def _as_srt(source: Path) -> Path:
    """Convert one subtitle file in the import's temporary directory."""
    suffix = source.suffix.lower()
    if suffix == ".srt":
        return source
    destination = source.with_name(f".{uuid.uuid4()}.srt")
    if suffix in {".ttml", ".dfxp", ".tt"}:
        # Run yt-dlp's XML converter in a bounded subprocess so malformed or
        # unresolvable TTML style chains cannot spin a worker forever.
        run_media_command(
            [
                sys.executable,
                "-c",
                "import pathlib, sys; from yt_dlp.utils import dfxp2srt; "
                "pathlib.Path(sys.argv[2]).write_text("
                "dfxp2srt(pathlib.Path(sys.argv[1]).read_bytes()), encoding='utf-8')",
                source,
                destination,
            ],
            timeout=30,
        )
    else:
        _ffmpeg_to_srt(source, destination)
    return destination


def extract_embedded_subtitles(
    source: Path, directory: Path
) -> dict[Script, tuple[Path, str]]:
    """Extract embedded text-based Chinese subtitle streams in a single demux pass."""
    result = run_media_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "s",
            "-show_streams",
            "-of",
            "json",
            source,
        ],
        timeout=30,
    )
    candidates = []
    for stream in json.loads(result.stdout or "{}").get("streams") or []:
        if (
            stream.get("codec_name") not in TEXT_SUBTITLE_CODECS
            or stream.get("index") is None
        ):
            continue
        tags = {
            k.lower(): str(v).strip()
            for k, v in (stream.get("tags") or {}).items()
            if v is not None
        }
        lang = tags.get("language", "").lower().replace("_", "-")
        if lang.split("-")[0] not in {"", "und", "mul", "zh", "zho", "chi", "cmn"}:
            continue
        destination = directory / f".embedded-{stream['index']}-{uuid.uuid4()}.srt"
        candidates.append((stream, lang, destination))

    if not candidates:
        return {}

    cmd: list[str | os.PathLike[str]] = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file",
        "-i",
        source,
    ]
    for stream, _, destination in candidates:
        # Output -ss 0 aligns extracted cues with the remuxed MP4's zero-based start.
        cmd.extend(
            [
                "-ss",
                "0",
                "-map",
                f"0:{stream['index']}",
                "-c:s",
                "text",
                "-f",
                "srt",
                destination,
            ]
        )
    try:
        run_media_command(cmd, timeout=TRANSCODE_TIMEOUT_SECONDS)
    except subprocess.CalledProcessError:
        logger.warning(
            "FFmpeg reported an error extracting embedded subtitles from %s; "
            "keeping any valid tracks",
            source.name,
            exc_info=True,
        )

    best = {}
    for stream, lang, destination in candidates:
        if not destination.is_file():
            continue
        _collapse_cue_blank_lines(destination)
        chars = _subtitle_characters(destination)
        han_count = count_chinese_characters(chars)
        if not chars or han_count / len(chars) <= 0.5:
            destination.unlink(missing_ok=True)
            continue
        parts = lang.split("-")
        tag = chinese_tag(
            "-".join(["zh", *parts[1:]]) if parts[0] in {"zho", "chi", "cmn"} else lang
        )
        fallback = tag if (tag and script_hint(tag)[0]) else "zh-Hans"
        language = display_language(Counter(chars), fallback, min_balance=2)
        script: Script = (
            "traditional" if script_hint(language)[0] == "traditional" else "simplified"
        )
        disp = stream.get("disposition") or {}
        rank = (
            not disp.get("forced", 0),
            not disp.get("comment", 0),
            han_count,
            bool(disp.get("default", 0)),
        )
        if script not in best or rank > best[script][0]:
            if script in best:
                best[script][1].unlink(missing_ok=True)
            best[script] = (rank, destination, language)
        else:
            destination.unlink(missing_ok=True)
    return {script: best[script][1:] for script in SCRIPTS if script in best}


def select_subtitles(temp_filename: Path) -> dict[Script, tuple[Path, str]]:
    base = temp_filename.with_suffix("")
    best = {}
    for source in sorted(base.parent.glob(f"{base.name}.*.*")):
        # yt-dlp can keep the output extension (subtitles.mp4.zh-Hans.srt)
        # or replace it (subtitles.zh-Hans.srt), depending on the video format.
        tag = source.stem.removeprefix(f"{temp_filename.name}.").removeprefix(
            f"{base.name}."
        )
        # Interrupted downloads can leave .vtt.part and fragment sidecars.
        if "." in tag or not source.is_file():
            continue
        script, priority = script_hint(tag)
        try:
            path = _as_srt(source)
            chars = _subtitle_characters(path)
            score = count_chinese_characters(chars) / len(chars) if chars else 0
        except Exception:
            logger.warning("Skipping unreadable subtitles %s", source, exc_info=True)
            continue
        if score > 0.5 and (script not in best or (priority, score) > best[script][:2]):
            best[script] = (priority, score, path, tag, chars)
    selected = {script: best[script][2:4] for script in SCRIPTS if script in best}
    if None in best and len(selected) < len(SCRIPTS):
        generic_path, _, generic_text = best[None][2:]
        if generic_text not in {best[script][4] for script in selected}:
            fallback = "zh-Hans" if not selected else "zh"
            language = display_language(Counter(generic_text), fallback, min_balance=2)
            detected, _ = script_hint(language)
            if detected and detected not in selected:
                selected[detected] = (generic_path, language)
    return {script: selected[script] for script in SCRIPTS if script in selected}


def _source_identity(info: dict, url: str) -> tuple[str, str]:
    extractor = str(info.get("extractor_key") or info.get("extractor") or "").strip()
    source_id = str(info.get("id") or "").strip()
    if not extractor or not source_id:
        raise ValueError("The site did not provide a video identity")

    extractor = extractor.casefold()
    if extractor == "generic":
        source_url = str(
            info.get("webpage_url") or info.get("original_url") or url
        ).strip()
        if not source_url:
            raise ValueError("The generic extractor did not provide a source URL")
        source_url, _ = urllib.parse.urldefrag(source_url)
        source_id = "url:" + hashlib.sha256(source_url.encode()).hexdigest()

    return extractor, source_id


def download_subtitles(url: str, temp_filename: Path, sub_langs: str = "zh.*") -> bool:
    """Download Chinese subtitles, returning True if yt-dlp reported a failure."""
    try:
        run_media_command(
            [
                sys.executable,
                "-m",
                "yt_dlp",
                "--no-playlist",
                "--playlist-items",
                "1",
                "--socket-timeout",
                "30",
                "--retries",
                "3",
                "--fragment-retries",
                "3",
                "--extractor-retries",
                "3",
                "--skip-download",
                "--write-subs",
                "--abort-on-unavailable-fragments",
                "--sub-langs",
                sub_langs,
                "--sub-format",
                "srt/vtt/best",
                "-o",
                temp_filename,
                "--",
                url,
            ],
            timeout=SUBTITLE_DOWNLOAD_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        logger.warning("Subtitle retrieval failed", exc_info=True)
        return True
    return False


def install_downloaded_subtitles(
    output_dir: Path,
    selected: dict[Script, tuple[Path, str]],
    retry_url: str | None,
) -> list[str]:
    metadata_path = output_dir / "video.pkl"
    with metadata_path.open("rb") as metadata_file:
        video: Video = pickle.load(metadata_file)
    if not selected and video.subtitle_retry_url == retry_url:
        return []

    installed = []
    with tempfile.TemporaryDirectory(prefix=".subtitles-", dir=output_dir) as directory:
        stage = Path(directory)
        try:
            for script, (path, tag) in selected.items():
                key = track_id(output_dir.name, script)
                destination = subtitle_path(key)
                if destination.exists():
                    continue
                count = count_chinese_characters(path.read_text(encoding="utf-8"))
                staged = stage / destination.name
                shutil.move(path, staged)
                os.replace(staged, destination)
                installed.append(key)
                video.set_subtitle_metadata(script, count, tag)

            all_installed = len(video_tracks(output_dir.name)) == len(SCRIPTS)
            video.subtitle_retry_url = None if all_installed else retry_url
            staged_metadata = stage / "video.pkl"
            staged_metadata.write_bytes(pickle.dumps(video))
            os.replace(staged_metadata, metadata_path)
        except Exception:
            for key in installed:
                subtitle_path(key).unlink(missing_ok=True)
            raise
    load_video_cached.cache_clear()
    return installed


@router.post("/retry-subtitles/{video_id}")
async def retry_subtitles(video_id: UUID):
    video = load_video_cached(str(video_id))
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    installed = video_tracks(video_id)
    retry_url = video.subtitle_retry_url
    if not retry_url or len(installed) == len(SCRIPTS):
        return {"status": "ok"}
    if video_id in active_subtitle_retries:
        raise HTTPException(
            status_code=409, detail="Subtitle retry is already in progress."
        )

    missing = [script for script in SCRIPTS if script not in installed]
    sub_langs = script_sublangs(missing[0]) if len(missing) == 1 else "zh.*"
    active_subtitle_retries.add(video_id)
    try:
        with tempfile.TemporaryDirectory(
            prefix="retry-subtitles-", dir=unique_temp_path("").parent
        ) as directory:
            temp_filename = Path(directory) / "subtitles.mp4"
            failed = await asyncio.to_thread(
                download_subtitles, retry_url, temp_filename, sub_langs
            )
            selected = await asyncio.to_thread(select_subtitles, temp_filename)
            current = load_video_cached(str(video_id))
            if not current:
                raise HTTPException(status_code=404, detail="Video not found")
            if current.subtitle_retry_url != retry_url:
                return {"status": "ok"}
            try:
                tracks = install_downloaded_subtitles(
                    get_video_path(video_id), selected, retry_url if failed else None
                )
            except OSError as error:
                logger.exception("Could not install subtitles for %s", video_id)
                raise HTTPException(
                    status_code=500, detail="Could not save subtitles."
                ) from error
    finally:
        active_subtitle_retries.discard(video_id)

    if not tracks and failed:
        raise HTTPException(status_code=502, detail="Subtitle download failed again.")
    for key in tracks:
        if settings.dictionary_generation.enabled:
            schedule_video_dictionary_job(key)
        else:
            asyncio.create_task(refresh_coverage("videos", key))
    return {"status": "ok"}


@router.post("/dismiss-subtitle-retry/{video_id}")
async def dismiss_subtitle_retry(video_id: UUID):
    if not load_video_cached(str(video_id)):
        raise HTTPException(status_code=404, detail="Video not found")
    install_downloaded_subtitles(get_video_path(video_id), {}, None)
    return {"status": "ok"}


def _extract_download_info(url: str) -> dict:
    result = run_media_command(
        [
            sys.executable,
            "-m",
            "yt_dlp",
            "--no-playlist",
            "--playlist-items",
            "1",
            "--socket-timeout",
            "30",
            "--retries",
            "3",
            "--extractor-retries",
            "3",
            "--dump-single-json",
            "--skip-download",
            "--",
            url,
        ],
        timeout=DOWNLOAD_INFO_TIMEOUT_SECONDS,
    )
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ValueError("The site returned invalid video information") from error
    if not isinstance(info, dict):
        raise ValueError("The site returned invalid video information")
    return info


def _first_video_info(info: dict) -> dict:
    for _ in range(20):
        if "entries" not in info:
            return info
        entries = [entry for entry in info.get("entries") or [] if entry]
        if not entries:
            raise ValueError("The site did not provide any videos")
        info = entries[0]
        if not isinstance(info, dict):
            raise ValueError("The site returned invalid video information")
    raise ValueError("The site returned too many nested playlists")


def extract_download_metadata(url: str) -> DownloadMetadata:
    info = _extract_download_info(url)
    followed_urls = set()
    for _ in range(20):
        info = _first_video_info(info)
        if info.get("_type") not in {"url", "url_transparent"} or info.get("formats"):
            break
        next_url = str(info.get("url") or "").strip()
        if not next_url or next_url in followed_urls:
            raise ValueError("The site did not resolve a video URL")
        followed_urls.add(next_url)
        info = _extract_download_info(next_url)
    else:
        raise ValueError("The site returned too many nested video references")

    title = str(info.get("title") or "").strip()
    if not title:
        raise ValueError("The site did not provide a video title")
    resolved_url = str(
        info.get("webpage_url") or info.get("original_url") or info.get("url") or ""
    ).strip()
    if not resolved_url:
        raise ValueError("The site did not provide a resolved video URL")

    return DownloadMetadata(
        title=title,
        source_identity=_source_identity(info, resolved_url),
        resolved_url=resolved_url,
    )


async def download_and_process(processing_id: UUID, metadata: DownloadMetadata):
    write_processing_status(
        processing_id,
        "downloading",
        title=metadata.title,
        source_identity=metadata.source_identity,
    )
    try:
        video_id, tracks = await asyncio.to_thread(
            process_video_download, processing_id, metadata
        )
    except subprocess.TimeoutExpired as error:
        logger.error(
            "Video download or processing timed out after %s seconds", error.timeout
        )
        write_processing_status(
            processing_id,
            "failed",
            title=metadata.title,
            source_identity=metadata.source_identity,
            detail=f"Download or processing timed out after {error.timeout} seconds.",
        )
        return
    except Exception as error:
        # The HTTP response has already been sent; failures must stay in this job.
        logger.exception(
            "Video download or processing failed: %s",
            getattr(error, "stderr", None) or error,
        )
        write_processing_status(
            processing_id,
            "failed",
            title=metadata.title,
            source_identity=metadata.source_identity,
            detail="Download or processing failed. See Recent issues for details.",
        )
        return

    write_processing_status(
        processing_id,
        "complete",
        title=metadata.title,
        source_identity=metadata.source_identity,
        video_id=video_id,
    )

    await _schedule_subtitle_jobs(tracks)


def process_video_download(
    processing_id: UUID, metadata: DownloadMetadata
) -> tuple[str, list[str]]:
    # Keep all downloader sidecars and partial files together for cleanup,
    # including when extraction, conversion, or subtitle processing fails.
    with tempfile.TemporaryDirectory(
        prefix="download-", dir=unique_temp_path("").parent
    ) as directory:
        return download_into_directory(
            Path(directory) / "video.mp4", processing_id, metadata
        )


def download_into_directory(
    temp_filename: Path,
    processing_id: UUID,
    metadata: DownloadMetadata,
) -> tuple[str, list[str]]:
    video_formats = (
        "(bestvideo[vcodec~='^(avc|h264)']/bestvideo[vcodec~='^(hev|hvc|h265)']/"
        f"bestvideo[vcodec~='^vp0?9']/bestvideo)[height<={MAX_DOWNLOAD_HEIGHT}]"
    )
    run_media_command(
        [
            sys.executable,
            "-m",
            "yt_dlp",
            "--no-playlist",
            "--playlist-items",
            "1",
            "--socket-timeout",
            "30",
            "--retries",
            "3",
            "--fragment-retries",
            "3",
            "--extractor-retries",
            "3",
            "-f",
            f"{video_formats}+bestaudio/best[height<={MAX_DOWNLOAD_HEIGHT}]",
            "--merge-output-format",
            "mp4",
            "--no-simulate",
            "-o",
            temp_filename,
            "--",
            metadata.resolved_url,
        ],
        timeout=DOWNLOAD_TIMEOUT_SECONDS,
    )
    if not temp_filename.is_file():
        raise ValueError("The site did not provide a downloadable video")

    subtitle_filename = temp_filename.with_name("subtitles.mp4")
    failed = download_subtitles(metadata.resolved_url, subtitle_filename)
    selected = select_subtitles(subtitle_filename)
    if len(selected) < len(SCRIPTS):
        try:
            embedded = extract_embedded_subtitles(temp_filename, temp_filename.parent)
            for script, candidate in embedded.items():
                selected.setdefault(script, candidate)
        except Exception:
            logger.warning(
                "Embedded subtitle extraction failed for %s",
                metadata.title,
                exc_info=True,
            )

    write_processing_status(
        processing_id,
        "processing",
        title=metadata.title,
        source_identity=metadata.source_identity,
    )
    original_title = metadata.title + ".mp4"
    _, output_dir = generate_video(
        temp_filename,
        original_title,
        source_identity=metadata.source_identity,
    )
    try:
        tracks = install_downloaded_subtitles(
            output_dir, selected, metadata.resolved_url if failed else None
        )
    except Exception:
        logger.exception("Failed to install subtitles for %s", metadata.title)
        tracks = []
    load_video_cached.cache_clear()
    return output_dir.name, tracks


class DownloadRequest(BaseModel):
    url: AnyHttpUrl


@router.post("/download-video")
async def download_video(request: DownloadRequest, background_tasks: BackgroundTasks):
    url = str(request.url)
    try:
        metadata = await asyncio.to_thread(extract_download_metadata, url)
    except subprocess.TimeoutExpired as error:
        logger.error(
            "Video information lookup timed out after %s seconds", error.timeout
        )
        raise HTTPException(
            status_code=504, detail="Video information lookup timed out."
        )
    except Exception as error:
        logger.error(
            "Video information lookup failed: %s",
            getattr(error, "stderr", None) or error,
        )
        raise HTTPException(
            status_code=422, detail="Could not retrieve video information."
        )

    processing_id = uuid.uuid4()
    conflict = register_download_job(processing_id, metadata)
    if conflict is not None:
        conflict_kind, conflict_title = conflict
        if conflict_kind == "active":
            detail = f'"{conflict_title}" is already being downloaded.'
        else:
            detail = f'"{conflict_title}" is already in the video library.'
        raise HTTPException(status_code=409, detail=detail)

    background_tasks.add_task(download_and_process, processing_id, metadata)
    return {
        "status": "queued",
        "processing_id": str(processing_id),
        "title": metadata.title,
    }


@router.get("/{video_id}/cover.jpg")
async def serve_thumbnail(video_id: UUID):
    """
    Serves the video thumbnail.
    """
    img_path = get_video_path(video_id, "cover.jpg")

    if not os.path.exists(img_path):
        raise HTTPException(status_code=404, detail="Image not found")

    return FileResponse(img_path)


@router.post("/delete/{video_id}")
async def delete_video(video_id: UUID):
    """
    Deletes a video folder and refreshes the cache.
    """
    video_id_string = str(video_id)
    video_path = get_video_path(video_id)

    if os.path.exists(video_path):
        try:
            # A partial deletion must not leave the dictionary job running.
            for script in SCRIPTS:
                cancel_video_dictionary_job(track_id(video_id_string, script))
            shutil.rmtree(video_path)
            remove_video_cache(video_id)
            load_video_cached.cache_clear()
        except Exception:
            logger.exception(f"Error deleting video {video_id_string}")
            raise HTTPException(status_code=500, detail="Failed to delete video")
    else:
        raise HTTPException(status_code=404, detail="video not found")

    return RedirectResponse(url=f"{VIDEO_BASE_PATH}/", status_code=303)


class VideoProgressRequest(BaseModel):
    video_id: UUID
    seconds_since_start: float


@router.post("/api/save-progress")
async def save_video_progress_api(data: VideoProgressRequest):
    save_video_progress(str(data.video_id), data.seconds_since_start)
    return {"status": "ok"}


@router.get("/watch/latest", response_class=HTMLResponse)
async def redirect_to_latest_video():
    """Resume the video with the most recently saved watch progress."""
    candidates = []
    if settings.paths.video_library.is_dir():
        for item in os.listdir(settings.paths.video_library):
            try:
                progress_path = get_video_progress_path(item)
                if progress_path.is_file():
                    candidates.append((progress_path.stat().st_mtime_ns, item))
            except (ValueError, OSError):
                continue

    for _, video_id in sorted(candidates, reverse=True):
        if load_video_cached(video_id):
            return RedirectResponse(
                url=f"{VIDEO_BASE_PATH}/watch/{video_id}", status_code=303
            )

    return RedirectResponse(url=f"{VIDEO_BASE_PATH}/", status_code=303)


def selected_script(tracks, preferences):
    preferred = preferences.get("subtitle_script")
    return preferred if preferred in tracks else next(iter(tracks), None)


@router.get("/watch/{video_id}", response_class=HTMLResponse)
async def watch_video(request: Request, video_id: UUID):
    """The main video player interface."""
    video_id_string = str(video_id)
    video = load_video_cached(video_id_string)
    if not video:
        raise HTTPException(status_code=404, detail="video not found")

    tracks = video_tracks(video_id)
    has_subtitles = bool(tracks)

    progress = load_video_progress(video_id_string)
    seconds_since_start = progress.get("seconds_since_start", 0)
    preferences = load_video_settings()

    active_words = set()
    suspended_words = set()
    known_words = set()
    if settings.anki.enabled:
        active_words, suspended_words, known_words = await asyncio.to_thread(
            get_anki_word_sets
        )

    return templates.TemplateResponse(
        request,
        "video_player.html",
        {
            "request": request,
            "video": video,
            "video_id": video_id_string,
            "initial_playback_time": seconds_since_start,
            "initial_playback_rate": preferences.get("playback_rate", 1),
            "autopause": preferences.get("autopause") is True,
            "subtitle_loop": preferences.get("subtitle_loop") is True,
            "controls_below": preferences.get("controls_layout") == "below",
            "gap_mode": preferences.get("gap_mode")
            if preferences.get("gap_mode") in ("normal", "fast", "skip")
            else "normal",
            "has_subtitles": has_subtitles,
            "can_retry_subtitles": bool(video.subtitle_retry_url)
            and len(tracks) < len(SCRIPTS),
            "scripts": SCRIPTS,
            "tracks": tracks,
            "active_script": selected_script(tracks, preferences),
            "track_languages": {
                script: video.track_language(script) for script in tracks
            },
            "transcript_mode": has_subtitles
            and preferences.get("subtitle_mode") == "transcript",
            "active_words": list(active_words),
            "suspended_words": list(suspended_words),
            "known_words": list(known_words),
            "local_vocabulary": load_local_vocabulary()
            if settings.anki.enabled
            else {"words": {}, "revision": 0},
            "anki_enabled": settings.anki.enabled,
            "video_base_path": VIDEO_BASE_PATH,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/{video_id}/subtitles")
def get_subtitles(video_id: TrackId):
    path = subtitle_path(video_id)
    if path.is_file():
        return FileResponse(
            path, media_type="text/plain", headers={"Cache-Control": "no-store"}
        )
    else:
        raise HTTPException(status_code=404, detail="subtitles not found")


@router.get("/api/video-dict/{video_id}", response_class=JSONResponse)
async def get_video_dict_api(request: Request, video_id: TrackId):
    video_id_string = str(video_id)
    return await conditional_dict_response(
        request,
        get_video_dict_path(video_id_string),
        lambda: load_video_dict_with_etag(video_id_string),
    )


class SaveVideoSortRequest(BaseModel):
    sort_order: str


class SaveVideoSubtitleScriptRequest(BaseModel):
    subtitle_script: Script


@router.post("/api/save-subtitle-script")
async def save_video_subtitle_script_api(data: SaveVideoSubtitleScriptRequest):
    preferences = load_video_settings()
    preferences["subtitle_script"] = data.subtitle_script
    save_video_settings(preferences)
    return {"status": "ok"}


class SaveVideoSubtitleModeRequest(BaseModel):
    subtitle_mode: Literal["subtitles", "transcript"]


class SaveVideoControlsLayoutRequest(BaseModel):
    controls_layout: Literal["overlay", "below"]


class SaveVideoPlaybackRateRequest(BaseModel):
    playback_rate: float

    @field_validator("playback_rate")
    @classmethod
    def supported_rate(cls, value: float) -> float:
        if value not in RATES:
            raise ValueError(
                "Playback speed must be between 0.5 and 2 in steps of 0.05"
            )
        return value


class SaveVideoSubtitlePlaybackRequest(BaseModel):
    autopause: bool
    gap_mode: Literal["normal", "fast", "skip"]
    subtitle_loop: bool = False


@router.post("/api/save-subtitle-playback")
async def save_video_subtitle_playback_api(data: SaveVideoSubtitlePlaybackRequest):
    current_settings = load_video_settings()
    current_settings.update(
        autopause=data.autopause,
        gap_mode=data.gap_mode,
        subtitle_loop=data.subtitle_loop,
    )
    save_video_settings(current_settings)
    return {"status": "ok"}


@router.post("/api/save-playback-rate")
async def save_video_playback_rate_api(data: SaveVideoPlaybackRateRequest):
    current_settings = load_video_settings()
    current_settings["playback_rate"] = data.playback_rate
    save_video_settings(current_settings)
    return {"status": "ok"}


@router.post("/api/save-subtitle-mode")
async def save_video_subtitle_mode_api(data: SaveVideoSubtitleModeRequest):
    current_settings = load_video_settings()
    current_settings["subtitle_mode"] = data.subtitle_mode
    save_video_settings(current_settings)
    return {"status": "ok"}


@router.post("/api/save-controls-layout")
async def save_video_controls_layout_api(data: SaveVideoControlsLayoutRequest):
    current_settings = load_video_settings()
    current_settings["controls_layout"] = data.controls_layout
    save_video_settings(current_settings)
    return {"status": "ok"}


@router.post("/api/save-sort")
async def save_video_sort_api(data: SaveVideoSortRequest):
    current_settings = load_video_settings()
    current_settings["sort_order"] = data.sort_order
    save_video_settings(current_settings)
    return {"status": "ok"}


def _video_progress_snapshot(video_id: str, duration: float) -> tuple[float, int]:
    progress_path = get_video_progress_path(video_id)
    has_progress = os.path.exists(progress_path)
    last_watch_time = os.path.getmtime(progress_path) if has_progress else 0
    progress_percentage = (
        video_progress_percentage(duration, load_video_progress(video_id))
        if has_progress
        else 0
    )
    return last_watch_time, progress_percentage


@router.get("/api/progress", response_class=JSONResponse)
async def get_videos_progress_api():
    progress_by_id = {}
    if os.path.exists(settings.paths.video_library):
        for item in os.listdir(settings.paths.video_library):
            try:
                video_path = get_video_path(item)
            except ValueError:
                continue
            if not os.path.isdir(video_path):
                continue
            progress_path = get_video_progress_path(item)
            if not os.path.exists(progress_path):
                progress_by_id[item] = {
                    "progress_percentage": 0,
                    "last_time": 0,
                }
                continue
            video = load_video_cached(item)
            if not video:
                continue
            duration = float(video.metadata.duration)
            last_watch_time, progress_percentage = _video_progress_snapshot(
                item, duration
            )
            progress_by_id[item] = {
                "progress_percentage": progress_percentage,
                "last_time": last_watch_time,
            }
    return JSONResponse(progress_by_id, headers={"Cache-Control": "no-store"})


@router.get("/", response_class=HTMLResponse)
async def video_library_view(request: Request):
    """Lists all available videos."""
    videos = []
    preferences = load_video_settings()
    coverage = (
        await asyncio.to_thread(library_result, "videos")
        if settings.anki.enabled
        else None
    )
    scores = coverage["items"] if coverage else {}

    if os.path.exists(settings.paths.video_library):
        for item in os.listdir(settings.paths.video_library):
            try:
                video_path = get_video_path(item)
            except ValueError:
                continue
            if os.path.isdir(video_path):
                video = load_video_cached(item)
                if not video:
                    continue

                duration = float(video.metadata.duration)
                last_watch_time, progress_percentage = _video_progress_snapshot(
                    item, duration
                )

                tracks = video_tracks(item)
                track_character_counts = {
                    script: video.traditional_character_count
                    if script == "traditional"
                    else video.character_count
                    for script in tracks
                }
                distinct_counts = set(track_character_counts.values())
                if len(distinct_counts) > 1:
                    character_counts = [
                        (script[0].upper(), count)
                        for script, count in track_character_counts.items()
                    ]
                else:
                    character_counts = [(None, next(iter(distinct_counts), 0))]
                videos.append(
                    {
                        "id": item,
                        "title": video.metadata.title,
                        "title_language": title_language(video.metadata.title),
                        "track_languages": {
                            key: video.track_language(key) for key in tracks
                        },
                        "duration": duration,
                        "duration_display": format_video_duration(duration),
                        "tracks": tracks,
                        "character_count": max(distinct_counts, default=0),
                        "character_counts": character_counts,
                        "scores": {key: scores.get(key, {}) for key in tracks.values()},
                        "coverage_simplified": scores.get(
                            tracks.get("simplified", ""), {}
                        ).get("coverage"),
                        "coverage_traditional": scores.get(
                            tracks.get("traditional", ""), {}
                        ).get("coverage"),
                        "tagged_cards_count": 0,
                        "cover_url": (f"{VIDEO_BASE_PATH}/{item}/{video.cover_image}"),
                        "processed_at": video.processed_at,
                        "last_watch_time": last_watch_time,
                        "progress_percentage": progress_percentage,
                    }
                )

    if settings.anki.enabled and videos:
        card_counts = await get_tagged_card_counts_async(
            [item["id"] for item in videos]
        )
        for item in videos:
            item["tagged_cards_count"] = card_counts.get(item["id"], 0)

    current_sort = preferences.get("sort_order", "title")
    if current_sort in {"coverage", "coverage_rev"}:
        preferred_script = (
            "traditional"
            if preferences.get("subtitle_script") == "traditional"
            else "simplified"
        )
        suffix = "_rev" if current_sort.endswith("_rev") else ""
        current_sort = f"coverage_{preferred_script}{suffix}"
    if not settings.anki.enabled and current_sort in {
        "coverage_simplified",
        "coverage_simplified_rev",
        "coverage_traditional",
        "coverage_traditional_rev",
    }:
        current_sort = "title"
    request_library_sync()
    return templates.TemplateResponse(
        request,
        "video_library.html",
        {
            "request": request,
            "videos": videos,
            "coverage": coverage,
            "anki_enabled": settings.anki.enabled,
            "video_enabled": settings.video.enabled,
            "video_base_path": VIDEO_BASE_PATH,
            "current_sort": current_sort,
        },
    )
