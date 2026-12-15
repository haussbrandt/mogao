import tempfile
import uuid
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator

from core.config import settings

Script = Literal["simplified", "traditional"]
SCRIPTS: tuple[Script, ...] = ("simplified", "traditional")

TEMP_DIRECTORY = Path(tempfile.gettempdir()) / "mogao"


def _normalize_uuid(value: str | UUID) -> str:
    """Return a canonical UUID string or raise ValueError."""
    return str(UUID(str(value)))


def named_temp_path(filename: str) -> Path:
    """Return a path with the given filename in Mogao's temporary directory."""
    candidate = Path(filename)
    if (
        not filename
        or "\0" in filename
        or "/" in filename
        or "\\" in filename
        or candidate.is_absolute()
        or candidate.name != filename
        or filename in {".", ".."}
    ):
        raise ValueError("Temporary filename must be a plain filename")

    TEMP_DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = TEMP_DIRECTORY / filename
    if path.resolve().parent != TEMP_DIRECTORY.resolve():
        raise ValueError("Temporary filename resolves outside the temporary directory")
    return path


def unique_temp_path(suffix: str) -> Path:
    """Return a UUID-named path inside Mogao's temporary directory."""
    return named_temp_path(f"{uuid.uuid4()}{suffix}")


def get_book_path(book_id: str | UUID, *parts: str) -> Path:
    safe_id = _normalize_uuid(book_id)
    return settings.paths.library.joinpath(safe_id, *parts)


def get_video_path(video_id: str | UUID, *parts: str) -> Path:
    safe_id = _normalize_uuid(video_id)
    return settings.paths.video_library.joinpath(safe_id, *parts)


def get_book_progress_path(book_id: str | UUID) -> Path:
    return get_book_path(book_id, "progress.json")


def get_book_settings_path() -> Path:
    return settings.paths.library / "settings.json"


def get_book_dict_path(book_id: str | UUID) -> Path:
    return get_book_path(book_id, "book_dict.json")


def get_video_progress_path(video_id: str | UUID) -> Path:
    return get_video_path(video_id, "progress.json")


def get_video_settings_path() -> Path:
    return settings.paths.video_library / "video_settings.json"


def get_video_dict_path(video_id: str | UUID) -> Path:
    return get_video_path(
        track_video_id(video_id), track_filename(video_id, "subtitles_dict.json")
    )


def track_id(video_id: str | UUID, script: Script) -> str:
    """Identify a subtitle track independently of the shared video and progress."""
    return _normalize_uuid(video_id) + (
        "-traditional" if script == "traditional" else ""
    )


def track_video_id(item_id: str) -> str:
    return _normalize_uuid(str(item_id).removesuffix("-traditional"))


def track_script(item_id: str) -> Script:
    return "traditional" if str(item_id).endswith("-traditional") else "simplified"


def track_filename(item_id: str, filename: str) -> str:
    if track_script(item_id) == "traditional":
        return filename.replace(".", "-traditional.", 1)
    return filename


def subtitle_path(item_id: str) -> Path:
    return get_video_path(
        track_video_id(item_id), track_filename(item_id, "subtitles.srt")
    )


def video_tracks(video_id: str | UUID) -> dict[Script, str]:
    return {
        script: key
        for script in SCRIPTS
        if subtitle_path(key := track_id(video_id, script)).is_file()
    }


def validate_track_id(value: str) -> str:
    return track_id(track_video_id(value), track_script(value))


TrackId = Annotated[str, AfterValidator(validate_track_id)]
