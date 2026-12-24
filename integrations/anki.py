import asyncio
import base64
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from functools import lru_cache
from html import escape, unescape
from itertools import batched

import ffmpeg
import requests
from elevenlabs.client import ElevenLabs

from core import coverage
from core.characters import RADICAL_EQUIVALENTS, comparison_key, normalize_radicals
from core.characters import matching_spans as find_word_spans
from core.config import AnkiKnownSource, settings
from core.language import chinese_tag, script_hint
from core.paths import named_temp_path
from integrations.llm_client import LLMResponseError, generate_json

logger = logging.getLogger(__name__)

ANKI_REQUEST_TIMEOUT_SECONDS = 10
ANKI_SYNC_TIMEOUT_SECONDS = 60
ANKI_TAG_COUNT_BATCH_SIZE = 100

ANKI_MODEL_CSS = """\
.card {
  font-family: arial;
  font-size: 10px;
  text-align: left;
  color: #222222;
  background-color: #fdf6e3;
}
.hanzi, .sentence, .english [lang]:lang(zh) {
  font-family: "Noto Sans CJK SC", "Noto Sans SC", "PingFang SC", "Microsoft YaHei", sans-serif;
}
.english [lang]:is(:lang(zh-Hant), :lang(zh-TW), :lang(zh-HK), :lang(zh-MO)),
.sentence [lang]:lang(zh-Hant),
.hanzi [lang="zh-Hant"] {
  font-family: "Noto Sans CJK TC", "Noto Sans TC", "PingFang TC", "Microsoft JhengHei", sans-serif;
}
/* Keep a language hint for system fallback fonts, even without Noto installed. */
.hanzi [lang="zh-Hant"] {
  display: none;
}
.card:has(.sentence [lang="zh-Hant"]) .hanzi [lang="zh-Hans"] {
  display: none;
}
.card:has(.sentence [lang="zh-Hant"]) .hanzi [lang="zh-Hant"] {
  display: inline;
}
.hanzi {
  font-size: 78px;
  text-align: center;
}
.sentence {
  font-size: 24px;
  text-align: left;
}
.pinyin {
  font-family: Gentium Plus;
  font-size: 22px;
  color: #005500;
  text-align: center;
}
.pinyinSen {
  font-family: Gentium Plus;
  font-size: 20px;
  color: #005500;
  text-align: left;
}
.english {
  font-family: Georgia;
  font-size: 16px;
}
.english > .entry-counterpart {
  text-align: center;
  font-size: 18px;
}
.meaningSent {
  font-family: Georgia;
  font-size: 16px;
  text-align: left;
}
.description {
  font-family: Georgia;
  font-size: 16px;
  color: #575757;
}
u {
  text-underline-offset: 4px;
  text-decoration-thickness: 3px;
}
"""


def underline_word(sentence: str, word: str) -> str:
    parts = []
    start = 0
    for index, end in find_word_spans(sentence, word):
        parts.append(escape(sentence[start:index], quote=False))
        parts.append(f"<u>{escape(sentence[index:end], quote=False)}</u>")
        start = end
    parts.append(escape(sentence[start:], quote=False))
    return "".join(parts)


def anki_sentence(sentence: str, word: str, language: str | None) -> str:
    html = underline_word(sentence, word)
    tag = chinese_tag(language)
    if not tag:
        return html
    script, _ = script_hint(tag)
    lang = {"traditional": "zh-Hant", "simplified": "zh-Hans"}.get(script, "zh")
    return f'<span lang="{lang}">{html}</span>'


def sentence_text(sentence: str) -> str:
    # Strip only our markup before decoding literal angle brackets in the text.
    if sentence.startswith(
        ('<span lang="zh-Hans">', '<span lang="zh-Hant">', '<span lang="zh">')
    ):
        sentence = sentence.partition(">")[2].removesuffix("</span>")
    return unescape(sentence.replace("<u>", "").replace("</u>", ""))


class Postprocessor:
    def __init__(self) -> None:
        self.batch_size = settings.postprocessing.text.batch_size
        self.timeout = settings.postprocessing.text.timeout
        self.last_timer_reset = time.time()
        self.lock = asyncio.Lock()
        self.timer_task = None
        self.next_run_at: float | None = None
        self.text_retry_at = 0.0
        self.eleven_client = None
        self._failed_card_ids_lock = threading.Lock()
        self._failed_card_ids_revision = 0
        self._failed_text_card_ids: frozenset[int] = frozenset()
        self._failed_audio_card_ids: frozenset[int] = frozenset()

    @property
    def failed_card_ids(self) -> frozenset[int]:
        with self._failed_card_ids_lock:
            return self._failed_text_card_ids | self._failed_audio_card_ids

    def _set_failed_text_card_ids(self, card_ids) -> None:
        with self._failed_card_ids_lock:
            self._failed_text_card_ids = frozenset(card_ids)
            self._failed_card_ids_revision += 1

    def _set_failed_audio_card_ids(self, card_ids) -> None:
        with self._failed_card_ids_lock:
            self._failed_audio_card_ids = frozenset(card_ids)
            self._failed_card_ids_revision += 1

    def _retain_failed_text_card_ids(self, card_ids) -> None:
        with self._failed_card_ids_lock:
            self._failed_text_card_ids &= frozenset(card_ids)
            self._failed_card_ids_revision += 1

    def _retain_failed_audio_card_ids(self, card_ids) -> None:
        with self._failed_card_ids_lock:
            self._failed_audio_card_ids &= frozenset(card_ids)
            self._failed_card_ids_revision += 1

    def reconcile_failed_card_ids(self) -> int:
        """Drop resolved failures and return the number of cards still pending."""
        with self._failed_card_ids_lock:
            revision = self._failed_card_ids_revision

        pending_text_card_ids = (
            _get_card_ids_for_tags((settings.anki.tags.needs_processing,))
            if settings.postprocessing.text.enabled
            else frozenset()
        )
        pending_audio_card_ids = (
            _get_card_ids_for_tags((settings.anki.tags.needs_audio,))
            if settings.postprocessing.audio.enabled
            else frozenset()
        )
        with self._failed_card_ids_lock:
            if revision == self._failed_card_ids_revision:
                self._failed_text_card_ids &= pending_text_card_ids
                self._failed_audio_card_ids &= pending_audio_card_ids
                self._failed_card_ids_revision += 1
        return len(pending_text_card_ids | pending_audio_card_ids)

    def initialize_clients(self) -> None:
        if settings.postprocessing.audio.enabled:
            self.eleven_client = ElevenLabs(
                api_key=os.environ["ELEVENLABS_API_KEY"], timeout=60
            )

    async def check_and_process(self, *, force: bool = False):
        async with self.lock:
            try:
                await call_anki_async("sync")
            except RuntimeError:
                logger.exception("Anki synchronization failed before postprocessing")
            if settings.postprocessing.text.enabled:
                processing_card_ids = await call_anki_async(
                    "findCards", query=f"tag:{settings.anki.tags.needs_processing}"
                )
                self._retain_failed_text_card_ids(processing_card_ids)
                logger.info(
                    f"Cards waiting for postprocessing: {len(processing_card_ids)}"
                )

                current_time = time.time()
                if len(processing_card_ids) > 0 and self.timer_task is None:
                    logger.info("Starting a new postprocessing timer")
                    self.last_timer_reset = current_time
                    self._schedule_text_timer()

                time_since_last = current_time - self.last_timer_reset
                cooldown_active = time.monotonic() < self.text_retry_at
                if processing_card_ids and cooldown_active and not force:
                    if (
                        self.next_run_at is None
                        or self.next_run_at < self.text_retry_at
                    ):
                        self._schedule_text_timer()
                    logger.info("LLM cooldown active; postponing card postprocessing")
                elif processing_card_ids and (
                    force
                    or len(processing_card_ids) >= self.batch_size
                    or time_since_last >= self.timeout
                ):
                    logger.info("Starting card postprocessing")
                    await self.run_text_postprocessing(processing_card_ids)

                    self.last_timer_reset = current_time
                    if (
                        self.timer_task
                        and self.timer_task is not asyncio.current_task()
                    ):
                        self.timer_task.cancel()

                    processing_card_ids = await call_anki_async(
                        "findCards",
                        query=f"tag:{settings.anki.tags.needs_processing}",
                    )
                    self._retain_failed_text_card_ids(processing_card_ids)

                    if processing_card_ids:
                        logger.info(
                            "Cards still waiting for postprocessing: "
                            f"{len(processing_card_ids)}"
                        )
                        logger.info("Starting a new postprocessing timer")
                        self._schedule_text_timer()
                    else:
                        self.timer_task = None
                else:
                    logger.info(
                        "Not running postprocessing yet; "
                        f"{time_since_last:.1f} seconds since last run"
                    )

            if settings.postprocessing.audio.enabled:
                audio_card_ids = await call_anki_async(
                    "findCards", query=f"tag:{settings.anki.tags.needs_audio}"
                )
                self._retain_failed_audio_card_ids(audio_card_ids)
                logger.info(f"Cards waiting for audio: {len(audio_card_ids)}")

                await self.run_audio_postprocessing(audio_card_ids)
                audio_card_ids = await call_anki_async(
                    "findCards", query=f"tag:{settings.anki.tags.needs_audio}"
                )
                self._retain_failed_audio_card_ids(audio_card_ids)

    def _schedule_text_timer(self) -> None:
        if self.timer_task and self.timer_task is not asyncio.current_task():
            self.timer_task.cancel()
        self.next_run_at = max(time.monotonic() + self.timeout, self.text_retry_at)
        self.timer_task = asyncio.create_task(self.start_timer())

    async def start_timer(self):
        try:
            await asyncio.sleep(max(0.0, self.next_run_at - time.monotonic()))
            await self.check_and_process()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scheduled postprocessing failed")
        finally:
            if self.timer_task is asyncio.current_task():
                self.timer_task = None
                self.next_run_at = None

    async def run_text_postprocessing(self, card_ids):
        failed_card_ids = set(card_ids)
        try:
            cards = await call_anki_async("cardsInfo", cards=card_ids)
            card_ids_by_note = {}
            batch_data_by_note = {}
            for card in cards:
                note_id = card["note"]
                card_ids_by_note.setdefault(note_id, set()).add(card["cardId"])
                fields = card["fields"]
                batch_data_by_note[note_id] = {
                    "id": note_id,
                    "source_text": sentence_text(
                        fields[settings.anki.fields.sentence]["value"]
                    ),
                    "source_word": fields[settings.anki.fields.word]["value"],
                }
            api_key = os.environ["POSTPROCESSING_API_KEY"]
            results = await call_llm_batch(api_key, list(batch_data_by_note.values()))
            for result in results:
                try:
                    note_id = result["id"]
                    note_card_ids = card_ids_by_note[note_id]

                    fields = {
                        settings.anki.fields.sentence_pinyin: result["sentence_pinyin"],
                        settings.anki.fields.sentence_meaning: result[
                            "sentence_meaning"
                        ],
                    }

                    await call_anki_async(
                        "updateNoteFields", note={"id": note_id, "fields": fields}
                    )
                    await call_anki_async(
                        "removeTags",
                        notes=[note_id],
                        tags=settings.anki.tags.needs_processing,
                    )
                    failed_card_ids.difference_update(note_card_ids)
                    logger.info(f"Processed Anki note {note_id}")
                except Exception:
                    logger.exception("Failed to postprocess an Anki note")
            if results:
                try:
                    await call_anki_async("sync")
                except RuntimeError:
                    logger.exception(
                        "Anki synchronization failed after text postprocessing"
                    )
        except LLMResponseError as error:
            if error.retry_at is None:
                raise
            self.text_retry_at = max(self.text_retry_at, error.retry_at)
            logger.warning(
                "Card postprocessing paused for %.1f seconds after LLM failure",
                max(0.0, self.text_retry_at - time.monotonic()),
            )
        finally:
            self._set_failed_text_card_ids(failed_card_ids)

    @lru_cache(maxsize=20)
    def call_elevenlabs_api(self, sentence_clean):
        if self.eleven_client is None:
            raise RuntimeError("ElevenLabs client has not been initialized")
        response = self.eleven_client.text_to_speech.convert_with_timestamps(
            voice_id=settings.postprocessing.audio.voice_id, text=sentence_clean
        )
        return response

    async def run_audio_postprocessing(self, card_ids):
        # TTS, audio files, ffmpeg and AnkiConnect all perform blocking I/O.
        try:
            failed_card_ids = await asyncio.to_thread(
                self._run_audio_postprocessing, card_ids
            )
        except Exception:
            self._set_failed_audio_card_ids(card_ids)
            raise
        else:
            self._set_failed_audio_card_ids(failed_card_ids)

    def _run_audio_postprocessing(self, card_ids):
        failed_card_ids = set(card_ids)
        cards = _get_anki_result("cardsInfo", cards=card_ids)
        for card in cards:
            try:
                card_id = card["cardId"]
                note_id = card["note"]
                source_text = card["fields"][settings.anki.fields.sentence]["value"]
                source_word = card["fields"][settings.anki.fields.word]["value"]
                logger.info(f"Adding audio to Anki note {note_id}")
                sentence_clean = sentence_text(source_text)
                response = self.call_elevenlabs_api(sentence_clean)
                audio64 = response.audio_base_64

                sentence = "".join(response.alignment.characters)
                span = next(find_word_spans(sentence, source_word), None)
                if span is None:
                    raise ValueError("Headword missing from speech alignment")
                start_index, end = span

                start_sec = response.alignment.character_start_times_seconds[
                    start_index
                ]
                end_sec = response.alignment.character_end_times_seconds[end - 1]

                sentence_audio_path = named_temp_path(f"{note_id}.mp3")
                word_audio_path = named_temp_path(f"{source_word}.mp3")
                with open(sentence_audio_path, "wb") as f:
                    f.write(base64.b64decode(audio64))

                input_file = ffmpeg.input(
                    str(sentence_audio_path), ss=start_sec, to=end_sec
                )
                output = ffmpeg.output(
                    input_file, str(word_audio_path)
                ).overwrite_output()
                subprocess.run(
                    ffmpeg.compile(output), capture_output=True, check=True, timeout=60
                )

                _get_anki_result(
                    "updateNoteFields",
                    note={
                        "id": note_id,
                        "fields": {},
                        "audio": [
                            {
                                "path": str(sentence_audio_path),
                                "filename": f"{note_id}.mp3",
                                "fields": [settings.anki.fields.sentence_audio],
                            },
                            {
                                "path": str(word_audio_path),
                                "filename": f"{source_word}.mp3",
                                "fields": [settings.anki.fields.word_audio],
                            },
                        ],
                    },
                )
                _get_anki_result(
                    "removeTags",
                    notes=[note_id],
                    tags=settings.anki.tags.needs_audio,
                )
                failed_card_ids.discard(card_id)
                logger.info(f"Added audio to Anki note {note_id}")
                if os.path.exists(word_audio_path):
                    os.remove(word_audio_path)
                if os.path.exists(sentence_audio_path):
                    os.remove(sentence_audio_path)
            except Exception:
                logger.exception(
                    f"Failed to add audio to Anki note {card.get('note', 'unknown')}"
                )

        try:
            _get_anki_result("sync", request_timeout=ANKI_SYNC_TIMEOUT_SECONDS)
        except RuntimeError:
            logger.exception("Anki synchronization failed after audio postprocessing")
        return failed_card_ids


_POSTPROCESSING_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "sentence_meaning": {"type": "string"},
                    "sentence_pinyin": {"type": "string"},
                },
                "required": [
                    "id",
                    "sentence_meaning",
                    "sentence_pinyin",
                ],
                "additionalProperties": False,
            },
        },
    },
    "required": ["results"],
    "additionalProperties": False,
}


async def call_llm_batch(api_key, batch_data):
    system_prompt = (
        "You are an expert Chinese language tutor. For each item, return its id, "
        "the English meaning of source_text and its pinyin transcription.\n\n"
        f"Input Data (JSON): {json.dumps(batch_data, ensure_ascii=False)}"
    )
    try:
        result = await generate_json(
            base_url=settings.postprocessing.text.base_url,
            api_key=api_key,
            model=settings.postprocessing.text.llm,
            prompt=system_prompt,
            response_schema=_POSTPROCESSING_RESPONSE_SCHEMA,
            schema_name="postprocessed_cards",
            timeout=60,
        )
        if not isinstance(result, dict) or not isinstance(result.get("results"), list):
            raise LLMResponseError("LLM response did not contain a results array")
        return result["results"]
    except Exception as error:
        logger.exception("LLM API request failed")
        if isinstance(error, LLMResponseError) and error.retry_at is not None:
            raise
        return []


_http_local = threading.local()


def _anki_session() -> requests.Session:
    session = getattr(_http_local, "session", None)
    if session is None:
        session = requests.Session()
        _http_local.session = session
    return session


def call_anki(action, *, request_timeout=None, **params):
    return _anki_session().post(
        settings.anki.url,
        json={"action": action, "params": params, "version": 6},
        timeout=request_timeout,
    )


async def call_anki_async(action, *, request_timeout=None, **params):
    """Run a checked AnkiConnect request without blocking the event loop."""
    if request_timeout is None:
        request_timeout = (
            ANKI_SYNC_TIMEOUT_SECONDS
            if action == "sync"
            else ANKI_REQUEST_TIMEOUT_SECONDS
        )
    return await asyncio.to_thread(
        _get_anki_result, action, request_timeout=request_timeout, **params
    )


def _get_card_ids_for_tags(tags: tuple[str, ...]) -> frozenset[int]:
    if not tags:
        return frozenset()

    card_ids = _get_anki_result(
        "findCards",
        query=_build_anki_filter_query((), tags),
    )
    if not isinstance(card_ids, list):
        raise RuntimeError("AnkiConnect returned an invalid card list")
    return frozenset(card_ids)


def get_mogao_card_count() -> int:
    return len(_get_card_ids_for_tags((settings.anki.tags.app,)))


def get_pending_postprocessing_card_count() -> int:
    tags = []
    if settings.postprocessing.text.enabled:
        tags.append(settings.anki.tags.needs_processing)
    if settings.postprocessing.audio.enabled:
        tags.append(settings.anki.tags.needs_audio)
    return len(_get_card_ids_for_tags(tuple(tags)))


def ensure_anki_available() -> None:
    try:
        response = call_anki("version", request_timeout=ANKI_REQUEST_TIMEOUT_SECONDS)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as error:
        raise RuntimeError(
            "Anki is enabled, but AnkiConnect is not available at "
            f"{settings.anki.url}. Start Anki with AnkiConnect installed or disable "
            "Anki in config.toml."
        ) from error

    if not isinstance(payload, dict):
        raise RuntimeError(
            "Anki is enabled, but AnkiConnect returned an invalid response"
        )

    if payload.get("error") is not None or payload.get("result") is None:
        raise RuntimeError(
            "Anki is enabled, but AnkiConnect returned an invalid response: "
            f"{payload.get('error') or payload!r}"
        )


def validate_anki_configuration() -> None:
    deck_names = _get_anki_result("deckNames")
    if not isinstance(deck_names, list):
        raise RuntimeError("AnkiConnect returned an invalid deck list")

    model_names = _get_anki_result("modelNames")
    if not isinstance(model_names, list):
        raise RuntimeError("AnkiConnect returned an invalid model list")

    deck_missing = settings.anki.deck not in deck_names
    model_missing = settings.anki.model not in model_names

    if not model_missing:
        _validate_anki_model_fields()

    if deck_missing or model_missing:
        missing_resources = []
        if deck_missing:
            missing_resources.append(f"Deck: {settings.anki.deck}")
        if model_missing:
            missing_resources.append(f"Note type: {settings.anki.model}")

        if not _confirm_anki_resource_creation(missing_resources):
            formatted_resources = ", ".join(missing_resources)
            raise RuntimeError(
                f"Anki configuration is missing {formatted_resources}. Create the "
                "missing resources in Anki or set anki.deck, anki.model, and "
                "anki.fields correctly in config.toml."
            )

        if model_missing:
            _create_anki_model()
        if deck_missing:
            _get_anki_result("createDeck", deck=settings.anki.deck)

        _validate_created_anki_resources(deck_missing, model_missing)
        deck_names = _get_anki_result("deckNames")
        if not isinstance(deck_names, list):
            raise RuntimeError("AnkiConnect returned an invalid deck list")

    _validate_anki_known_sources(deck_names)


def _validate_anki_model_fields() -> None:
    model_fields = _get_anki_result("modelFieldNames", modelName=settings.anki.model)
    if not isinstance(model_fields, list):
        raise RuntimeError(
            f"AnkiConnect returned an invalid field list for model: "
            f"{settings.anki.model}"
        )

    required_fields = settings.anki.fields.model_dump()
    if not settings.postprocessing.audio.enabled:
        required_fields.pop("word_audio")
        if not settings.video.enabled:
            required_fields.pop("sentence_audio")
    if not settings.video.enabled:
        required_fields.pop("sentence_image")

    missing_fields = {
        config_name: field_name
        for config_name, field_name in required_fields.items()
        if field_name not in model_fields
    }
    if missing_fields:
        formatted_fields = ", ".join(
            f"{config_name}={field_name!r}"
            for config_name, field_name in missing_fields.items()
        )
        raise RuntimeError(
            f"Anki model {settings.anki.model!r} is missing configured fields: "
            f"{formatted_fields}"
        )


def _confirm_anki_resource_creation(missing_resources: list[str]) -> bool:
    if not sys.stdin.isatty():
        return False

    print("The following Anki resources are missing:")
    for resource in missing_resources:
        print(f"- {resource}")

    try:
        response = input("Create them now? [y/N] ")
    except EOFError:
        return False
    return response.strip().lower() in {"y", "yes"}


def _create_anki_model() -> None:
    configured_fields = list(settings.anki.fields.model_dump().values())
    _get_anki_result(
        "createModel",
        modelName=settings.anki.model,
        inOrderFields=configured_fields,
        css=ANKI_MODEL_CSS,
        isCloze=False,
        cardTemplates=[
            {
                "Name": "Card 1",
                "Front": _anki_model_front_template(),
                "Back": _anki_model_back_template(),
            }
        ],
    )


def _anki_headword() -> str:
    # CSS selects one rendering of the same plain Word field on both sides.
    word = _anki_field(settings.anki.fields.word)
    return (
        '<div class="hanzi">'
        f'<span lang="zh-Hans">{word}</span>'
        f'<span lang="zh-Hant">{word}</span>'
        "</div>"
    )


def _anki_model_front_template() -> str:
    fields = settings.anki.fields
    return f"""\
{_anki_headword()}
<div class=pinyin><br></div>
<div class=english><br></div>
<div class=description><br></div>
<hr>
<div class=sentence>{_anki_field(fields.sentence)}</div>"""


def _anki_model_back_template() -> str:
    fields = settings.anki.fields
    return f"""\
{_anki_headword()}
<div class=pinyin>{_anki_field(fields.pinyin)}</div>
<div class=english>{_anki_field(fields.meaning)}</div>
<hr>
<div class=sentence>{_anki_field(fields.sentence)}</div>
<div class=pinyinSen>{_anki_field(fields.sentence_pinyin)}</div>
<div class=meaningSent>{_anki_field(fields.sentence_meaning)}</div>

{_anki_field(fields.word_audio)}
{_anki_field(fields.sentence_audio)}

<br>
{_anki_field(fields.sentence_image)}"""


def _anki_field(field_name: str) -> str:
    return "{{" + field_name + "}}"


def _validate_created_anki_resources(
    deck_was_missing: bool, model_was_missing: bool
) -> None:
    if deck_was_missing:
        deck_names = _get_anki_result("deckNames")
        if not isinstance(deck_names, list) or settings.anki.deck not in deck_names:
            raise RuntimeError(
                f"Failed to create configured Anki deck: {settings.anki.deck}"
            )

    if model_was_missing:
        model_names = _get_anki_result("modelNames")
        if not isinstance(model_names, list) or settings.anki.model not in model_names:
            raise RuntimeError(
                f"Failed to create configured Anki model: {settings.anki.model}"
            )
        _validate_anki_model_fields()


def _get_anki_result(
    action: str,
    *,
    request_timeout=ANKI_REQUEST_TIMEOUT_SECONDS,
    notify_coverage_on_sync: bool = True,
    **params,
):
    try:
        response = call_anki(action, request_timeout=request_timeout, **params)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as error:
        raise RuntimeError(f"AnkiConnect action {action!r} failed") from error

    if not isinstance(payload, dict):
        raise RuntimeError(
            f"AnkiConnect action {action!r} returned an invalid response"
        )
    if payload.get("error") is not None:
        raise RuntimeError(f"AnkiConnect action {action!r} failed: {payload['error']}")
    if "result" not in payload:
        raise RuntimeError(
            f"AnkiConnect action {action!r} returned an invalid response"
        )
    if action == "sync" and notify_coverage_on_sync:
        coverage.request_anki_refresh()
    return payload["result"]


def _get_anki_multi_results(
    actions: Sequence[dict],
    *,
    request_timeout=ANKI_REQUEST_TIMEOUT_SECONDS,
) -> list:
    if not actions:
        return []
    payload_actions = [{"version": 6, **action} for action in actions]
    results = _get_anki_result(
        "multi", request_timeout=request_timeout, actions=payload_actions
    )
    if not isinstance(results, list) or len(results) != len(actions):
        raise RuntimeError("AnkiConnect action 'multi' returned an invalid response")

    unwrapped = []
    for spec, item in zip(actions, results):
        action_name = spec.get("action", "unknown")
        if isinstance(item, dict) and "error" in item and "result" in item:
            if item["error"] is not None:
                raise RuntimeError(
                    f"AnkiConnect action {action_name!r} failed: {item['error']}"
                )
            unwrapped.append(item["result"])
        else:
            unwrapped.append(item)
    return unwrapped


def get_tagged_card_counts(item_ids: Sequence[str]) -> dict[str, int]:
    """Return live card counts for each app-{item_id} tag in bounded batches."""
    if not item_ids:
        return {}
    tag_prefix = settings.anki.tags.app
    counts = {}
    for batch in batched(item_ids, ANKI_TAG_COUNT_BATCH_SIZE):
        actions = [
            {
                "action": "findCards",
                "params": {"query": f"tag:{tag_prefix}-{item_id}"},
            }
            for item_id in batch
        ]
        results = _get_anki_multi_results(actions)
        for item_id, card_ids in zip(batch, results):
            if not isinstance(card_ids, list):
                raise RuntimeError("AnkiConnect returned an invalid card list")
            counts[item_id] = len(card_ids)
    return counts


async def get_tagged_card_counts_async(item_ids: Sequence[str]) -> dict[str, int]:
    return await asyncio.to_thread(get_tagged_card_counts, tuple(item_ids))


def _quote_anki_search_value(value: str) -> str:
    escaped_value = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped_value}"'


def _build_anki_filter_query(decks: tuple[str, ...], tags: tuple[str, ...]) -> str:
    filters = []
    for filter_name, values in (("deck", decks), ("tag", tags)):
        terms = [f"{filter_name}:{_quote_anki_search_value(value)}" for value in values]
        if len(terms) == 1:
            filters.append(terms[0])
        elif terms:
            filters.append(f"({' OR '.join(terms)})")

    if not filters:
        raise ValueError("an Anki search requires at least one deck or tag")
    return " ".join(filters)


def _known_source_description(source: AnkiKnownSource) -> str:
    filters = []
    if source.decks:
        filters.append(f"decks={list(source.decks)!r}")
    if source.tags:
        filters.append(f"tags={list(source.tags)!r}")
    return ", ".join(filters)


def _known_source_query(
    source: AnkiKnownSource, existing_decks: set[str]
) -> str | None:
    source_decks = tuple(deck for deck in source.decks if deck in existing_decks)
    if source.decks and not source_decks:
        return None
    return _build_anki_filter_query(source_decks, source.tags)


def _word_cards(query: str, field_name: str, source_description: str):
    card_ids = _get_anki_result("findCards", query=query)
    if not isinstance(card_ids, list):
        raise RuntimeError("AnkiConnect returned an invalid card list")
    if not card_ids:
        return

    cards = _get_anki_result("cardsInfo", cards=card_ids)
    if not isinstance(cards, list) or len(cards) != len(card_ids):
        raise ValueError("AnkiConnect returned incomplete card information")

    for card in cards:
        fields = card.get("fields") if isinstance(card, dict) else None
        if not isinstance(fields, dict):
            raise RuntimeError("AnkiConnect returned invalid card fields")
        if field_name not in fields:
            card_id = card.get("cardId", "unknown")
            deck_name = card.get("deckName", "unknown")
            raise RuntimeError(
                f"Anki card {card_id} in deck {deck_name!r} matched "
                f"{source_description}, but does not have the configured word "
                f"field {field_name!r}"
            )

        field = fields[field_name]
        if not isinstance(field, dict) or not isinstance(field.get("value"), str):
            raise RuntimeError(
                f"AnkiConnect returned an invalid value for field {field_name!r}"
            )
        if field["value"]:
            yield normalize_radicals(field["value"]), card


def _get_words_from_anki_query(
    query: str, field_name: str, source_description: str
) -> set[str]:
    return {word for word, _ in _word_cards(query, field_name, source_description)}


_note_fields_lock = threading.Lock()
# Maps note_id -> (mod, fetched_at, checked_fields, {present_field: value})
_note_fields_cache: dict[int, tuple[int, int, frozenset[str], dict[str, str]]] = {}


def _load_note_fields(
    note_ids: Sequence[int],
    required_fields: frozenset[str],
    *,
    prune_cache: bool = False,
) -> dict[int, dict[str, str]]:
    """Fetch note fields incrementally using live notesModTime + notesInfo."""
    unique_ids = list(dict.fromkeys(note_ids))
    if not unique_ids:
        if prune_cache:
            with _note_fields_lock:
                _note_fields_cache.clear()
        return {}

    mod_entries = _get_anki_result("notesModTime", notes=unique_ids)
    if not isinstance(mod_entries, list) or len(mod_entries) != len(unique_ids):
        raise ValueError("AnkiConnect returned incomplete note modification times")

    live_mods: dict[int, int] = {}
    for entry in mod_entries:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("noteId"), int)
            or not isinstance(entry.get("mod"), int)
        ):
            raise RuntimeError("AnkiConnect returned invalid note modification times")
        live_mods[entry["noteId"]] = entry["mod"]

    if len(live_mods) != len(unique_ids) or any(
        nid not in live_mods for nid in unique_ids
    ):
        raise ValueError("AnkiConnect returned mismatched note modification times")

    resolved: dict[int, dict[str, str]] = {}
    stale_ids: list[int] = []
    with _note_fields_lock:
        for nid in unique_ids:
            mod = live_mods[nid]
            cached = _note_fields_cache.get(nid)
            # Anki's mod has 1-second resolution; only trust entries fetched after
            # the modification second (plus a 1-second margin) has safely elapsed.
            if (
                cached is not None
                and cached[0] == mod
                and cached[1] > mod + 1
                and required_fields <= cached[2]
            ):
                resolved[nid] = cached[3]
            else:
                stale_ids.append(nid)

    if stale_ids:
        fetched_at = int(time.time())
        notes = _get_anki_result("notesInfo", notes=stale_ids)
        if not isinstance(notes, list) or len(notes) != len(stale_ids):
            raise ValueError("AnkiConnect returned incomplete note information")
        fetched: dict[int, tuple[int, int, frozenset[str], dict[str, str]]] = {}
        for expected_nid, note in zip(stale_ids, notes):
            fields = note.get("fields") if isinstance(note, dict) else None
            note_id = note.get("noteId") if isinstance(note, dict) else None
            if not isinstance(fields, dict) or note_id != expected_nid:
                raise RuntimeError("AnkiConnect returned invalid note fields")
            extracted: dict[str, str] = {}
            for field_name in required_fields:
                if field_name not in fields:
                    continue
                field = fields[field_name]
                if not isinstance(field, dict) or not isinstance(
                    field.get("value"), str
                ):
                    raise RuntimeError(
                        "AnkiConnect returned an invalid value for field "
                        f"{field_name!r}"
                    )
                extracted[field_name] = field["value"]
            mod = note.get("mod")
            if not isinstance(mod, int):
                mod = live_mods[note_id]
            fetched[note_id] = (mod, fetched_at, required_fields, extracted)
            resolved[note_id] = extracted

        with _note_fields_lock:
            for nid, (mod, ts, checked, values) in fetched.items():
                existing = _note_fields_cache.get(nid)
                if (
                    existing is not None
                    and existing[0] == mod
                    and existing[1] > mod + 1
                ):
                    _note_fields_cache[nid] = (
                        mod,
                        min(existing[1], ts),
                        existing[2] | checked,
                        {**existing[3], **values},
                    )
                else:
                    _note_fields_cache[nid] = (mod, ts, checked, values)

    if prune_cache:
        live_id_set = set(unique_ids)
        with _note_fields_lock:
            for nid in list(_note_fields_cache):
                if nid not in live_id_set:
                    del _note_fields_cache[nid]

    return resolved


def _extract_words_from_notes(
    note_ids: Sequence[int],
    note_fields: dict[int, dict[str, str]],
    field_name: str,
    source_description: str,
) -> set[str]:
    words = set()
    for note_id in note_ids:
        fields = note_fields[note_id]
        if field_name not in fields:
            raise RuntimeError(
                f"Anki note {note_id} matched {source_description}, "
                f"but does not have the configured word field {field_name!r}"
            )
        value = fields[field_name]
        if value:
            words.add(normalize_radicals(value))
    return words


def _validate_anki_known_sources(deck_names: list[str]) -> None:
    existing_decks = set(deck_names)
    sources_with_queries: list[tuple[AnkiKnownSource, str]] = []
    for source in settings.anki.known_sources:
        query = _known_source_query(source, existing_decks)
        if query is not None:
            sources_with_queries.append((source, query))
    if not sources_with_queries:
        return

    actions = [
        {"action": "findNotes", "params": {"query": query}}
        for _, query in sources_with_queries
    ]
    results = _get_anki_multi_results(actions)
    note_groups: list[tuple[AnkiKnownSource, list[int]]] = []
    all_note_ids: list[int] = []
    required_fields: set[str] = set()
    for (source, _), note_ids in zip(sources_with_queries, results):
        if not isinstance(note_ids, list):
            raise RuntimeError("AnkiConnect returned an invalid note list")
        note_groups.append((source, note_ids))
        all_note_ids.extend(note_ids)
        if note_ids:
            required_fields.add(source.field)

    if not all_note_ids:
        return
    note_fields = _load_note_fields(all_note_ids, frozenset(required_fields))
    for source, note_ids in note_groups:
        _extract_words_from_notes(
            note_ids,
            note_fields,
            source.field,
            f"known-word source ({_known_source_description(source)})",
        )


# Serialize the check and write across tabs, even if a request is cancelled
# while the worker is waiting for AnkiConnect.
_note_lock = threading.Lock()


async def add_anki_note(note: dict, *, replace_suspended: bool = False) -> None:
    await asyncio.to_thread(_add_anki_note, note, replace_suspended)


def _suspended_note(query: str, word: str):
    """Only replace one exact spelling, with all siblings in the suspended set."""
    cards = {
        card["cardId"]: card
        for spelling, card in _word_cards(
            query + " is:suspended", settings.anki.fields.word, "the destination deck"
        )
        if spelling == word
    }
    notes = {card["note"] for card in cards.values()}
    if len(notes) != 1:
        raise RuntimeError("Expected one suspended note for the selected spelling")
    original = notes.pop()
    # deleteNotes also deletes siblings that are active or in other decks.
    siblings = _get_anki_result("findCards", query=f"nid:{original}")
    if not isinstance(siblings, list) or set(siblings) != cards.keys():
        raise RuntimeError("Cannot confirm that all sibling cards can be replaced")
    return original, {
        cid: (card["deckName"], card["fields"], card.get("tags"))
        for cid, card in cards.items()
    }


def _add_anki_note(note: dict, replace_suspended: bool) -> None:
    field = settings.anki.fields.word
    word = normalize_radicals(note["fields"][field])
    key = comparison_key(word)
    if not key.strip():
        raise ValueError("Missing Anki headword")

    # Narrow the search without losing old radical spellings. Anki's * allows
    # gaps and _ matches one character. Always verify the actual field below.
    pattern = "*".join(
        c if c.isalnum() and c not in RADICAL_EQUIVALENTS else "_" for c in key
    )
    deck = _build_anki_filter_query((settings.anki.deck,), ())
    query = deck + " " + _quote_anki_search_value(f"{field}:{pattern}")
    with _note_lock:
        check = query + " -is:suspended" if replace_suspended else query
        if any(
            comparison_key(value) == key
            for value, _ in _word_cards(check, field, "the destination deck")
        ):
            raise RuntimeError("An Anki note already exists for this word")
        snapshot = _suspended_note(query, word) if replace_suspended else None
        if snapshot:
            note = {**note, "options": {"allowDuplicate": True}}

        created = _get_anki_result("addNote", note=note)
        if type(created) is not int or created <= 0:
            raise RuntimeError("Anki did not confirm a new note")
        if snapshot:
            original, _ = snapshot
            if created == original or _suspended_note(query, word) != snapshot:
                raise RuntimeError("Suspended note changed during replacement")
            _get_anki_result("deleteNotes", notes=[original])


def get_anki_word_sets(*, sync: bool = True) -> tuple[set[str], set[str], set[str]]:
    """Return active and suspended destination words, plus all known words."""
    revision = coverage.anki_revision()
    if sync:
        _get_anki_result("sync", request_timeout=None, notify_coverage_on_sync=False)

    try:
        deck_query = _build_anki_filter_query((settings.anki.deck,), ())
        step_a_results = _get_anki_multi_results(
            [
                {"action": "deckNames"},
                {
                    "action": "findCards",
                    "params": {"query": deck_query + " -is:suspended"},
                },
                {
                    "action": "findCards",
                    "params": {"query": deck_query + " is:suspended"},
                },
            ]
        )
        deck_names = step_a_results[0]
        if not isinstance(deck_names, list):
            raise RuntimeError("AnkiConnect returned an invalid deck list")
        existing_decks = set(deck_names)

        active_card_ids = step_a_results[1]
        suspended_card_ids = step_a_results[2]
        if not isinstance(active_card_ids, list) or not isinstance(
            suspended_card_ids, list
        ):
            raise RuntimeError("AnkiConnect returned an invalid card list")

        sources_with_queries: list[tuple[AnkiKnownSource, str]] = []
        for source in settings.anki.known_sources:
            query = _known_source_query(source, existing_decks)
            if query is not None:
                sources_with_queries.append((source, query))

        step_b_actions = []
        if active_card_ids:
            step_b_actions.append(
                {"action": "cardsToNotes", "params": {"cards": active_card_ids}}
            )
        if suspended_card_ids:
            step_b_actions.append(
                {"action": "cardsToNotes", "params": {"cards": suspended_card_ids}}
            )
        for _, query in sources_with_queries:
            step_b_actions.append({"action": "findNotes", "params": {"query": query}})

        step_b_results = _get_anki_multi_results(step_b_actions)
        result_index = 0
        active_note_ids: list[int] = []
        if active_card_ids:
            active_note_ids = step_b_results[result_index]
            result_index += 1
            if not isinstance(active_note_ids, list):
                raise RuntimeError("AnkiConnect returned an invalid note list")
        suspended_note_ids: list[int] = []
        if suspended_card_ids:
            suspended_note_ids = step_b_results[result_index]
            result_index += 1
            if not isinstance(suspended_note_ids, list):
                raise RuntimeError("AnkiConnect returned an invalid note list")

        source_note_groups: list[tuple[AnkiKnownSource, list[int]]] = []
        for (source, _), raw_note_ids in zip(
            sources_with_queries, step_b_results[result_index:]
        ):
            if not isinstance(raw_note_ids, list):
                raise RuntimeError("AnkiConnect returned an invalid note list")
            source_note_groups.append((source, raw_note_ids))

        all_note_ids: list[int] = [*active_note_ids, *suspended_note_ids]
        required_fields = {settings.anki.fields.word}
        for source, note_ids in source_note_groups:
            all_note_ids.extend(note_ids)
            if note_ids:
                required_fields.add(source.field)

        note_fields = _load_note_fields(
            all_note_ids, frozenset(required_fields), prune_cache=True
        )

        description = f"the destination deck {settings.anki.deck!r}"
        active = _extract_words_from_notes(
            active_note_ids, note_fields, settings.anki.fields.word, description
        )
        suspended = _extract_words_from_notes(
            suspended_note_ids, note_fields, settings.anki.fields.word, description
        )
        known_words = active | suspended

        for source, note_ids in source_note_groups:
            known_words.update(
                _extract_words_from_notes(
                    note_ids,
                    note_fields,
                    source.field,
                    f"known-word source ({_known_source_description(source)})",
                )
            )
    except Exception:
        if sync:
            coverage.request_anki_refresh()
        raise

    coverage.remember_anki_words(known_words, expected_revision=revision)
    return active, suspended, known_words


def get_all_words_from_anki_deck(deck_name: str, field_name: str) -> set[str]:
    """Return values of ``field_name`` from all cards in ``deck_name``."""
    _get_anki_result("sync", request_timeout=None)
    query = _build_anki_filter_query((deck_name,), ())
    return _get_words_from_anki_query(query, field_name, f"deck {deck_name!r}")
