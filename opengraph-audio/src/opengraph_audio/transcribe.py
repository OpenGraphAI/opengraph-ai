"""Transcribe audio files with Azure Speech MAI-Transcribe.

API reference:
https://learn.microsoft.com/en-us/azure/ai-services/speech-service/mai-transcribe
"""

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError

from opengraph_audio.schema import AudioSource, Transcript, TranscriptSegment, TranscriptWord

# Formats listed by Microsoft for MAI-Transcribe: WAV, MP3, FLAC, Ogg-Opus.
SUPPORTED_FORMATS = frozenset({"wav", "mp3", "flac", "ogg", "opus"})
MAX_FILE_SIZE_BYTES = 25_000_000
DEFAULT_MODEL = "MAI-Transcribe-2"
API_VERSION = "2025-10-15"
TRANSCRIBE_PATH = "/speechtotext/transcriptions:transcribe"
REQUEST_TIMEOUT_SECONDS = 120.0
MAX_ERROR_BODY_CHARS = 500


class TranscriptionError(RuntimeError):
    """Raised when an audio file cannot be transcribed."""


def transcribe_audio(
    audio_path: Path,
    model: str | None = None,
    language: str | None = None,
    client: httpx.Client | None = None,
) -> Transcript:
    audio_path = Path(audio_path)
    audio_format = _validate_audio_file(audio_path)
    credentials = _read_azure_credentials()
    selected_model = model or os.environ.get("OPENGRAPH_AUDIO_MODEL") or DEFAULT_MODEL
    audio_bytes = audio_path.read_bytes()

    payload = _post_transcription(
        (audio_path.name, audio_bytes), _build_definition(selected_model, language), credentials, client
    )
    source = AudioSource(
        path=str(audio_path),
        filename=audio_path.name,
        format=audio_format,
        size_bytes=len(audio_bytes),
        sha256=hashlib.sha256(audio_bytes).hexdigest(),
    )
    try:
        return _build_transcript(payload, source, selected_model, language)
    except ValidationError as exc:
        raise TranscriptionError(f"Azure Speech returned an invalid transcript: {exc}") from None


def _validate_audio_file(audio_path: Path) -> str:
    if not audio_path.is_file():
        raise TranscriptionError(f"Audio file not found: {audio_path}")

    audio_format = audio_path.suffix.lower().lstrip(".")
    if audio_format not in SUPPORTED_FORMATS:
        supported = ", ".join(sorted(SUPPORTED_FORMATS))
        raise TranscriptionError(
            f"Unsupported audio format '{audio_format or '(none)'}' for {audio_path.name}; "
            f"supported formats: {supported}"
        )

    size_bytes = audio_path.stat().st_size
    if size_bytes > MAX_FILE_SIZE_BYTES:
        raise TranscriptionError(
            f"Audio file {audio_path.name} is {size_bytes:,} bytes; "
            f"the limit is {MAX_FILE_SIZE_BYTES:,} bytes"
        )
    return audio_format


def _read_azure_credentials() -> tuple[str, str]:
    key = os.environ.get("AZURE_SPEECH_KEY")
    endpoint = os.environ.get("AZURE_SPEECH_ENDPOINT")
    missing = [name for name, value in
               (("AZURE_SPEECH_KEY", key), ("AZURE_SPEECH_ENDPOINT", endpoint)) if not value]
    if missing:
        raise TranscriptionError(f"Missing environment variable(s): {', '.join(missing)}")
    return key, endpoint.rstrip("/")


def _build_definition(model: str, language: str | None) -> dict[str, Any]:
    definition: dict[str, Any] = {
        "enhancedMode": {
            "enabled": True,
            "model": model,
            "modelOptions": {"timestamps": "word"},
        },
    }
    if language:
        definition["locales"] = [language]
    return definition


def _post_transcription(
    audio_file: tuple[str, bytes],
    definition: dict[str, Any],
    credentials: tuple[str, str],
    client: httpx.Client | None,
) -> dict[str, Any]:
    key, endpoint = credentials
    http_client = client or httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS)
    try:
        response = http_client.post(
            f"{endpoint}{TRANSCRIBE_PATH}",
            params={"api-version": API_VERSION},
            headers={"Ocp-Apim-Subscription-Key": key},
            files={"audio": audio_file},
            data={"definition": json.dumps(definition)},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        message = _redact(f"{type(exc).__name__}: {exc}", key)
        raise TranscriptionError(f"Azure Speech request failed: {message}") from None
    finally:
        if client is None:
            http_client.close()

    if response.is_error:
        body = _redact(response.text, key)[:MAX_ERROR_BODY_CHARS]
        raise TranscriptionError(f"Azure Speech returned HTTP {response.status_code}: {body}")
    try:
        payload = response.json()
    except ValueError:
        raise TranscriptionError("Azure Speech returned a non-JSON response") from None
    if not isinstance(payload, dict):
        raise TranscriptionError("Azure Speech returned JSON that is not an object")
    return payload


def _redact(text: str, secret: str) -> str:
    return text.replace(secret, "[REDACTED]")


def _build_transcript(
    payload: dict[str, Any],
    source: AudioSource,
    model: str,
    language: str | None,
) -> Transcript:
    text = " ".join(p.get("text", "") for p in payload.get("combinedPhrases", [])).strip()
    if not text:
        raise TranscriptionError(f"Azure Speech returned no transcript text for {source.filename}")

    phrases = payload.get("phrases", [])
    return Transcript(
        source=source,
        text=text,
        language=language or next((p["locale"] for p in phrases if p.get("locale")), None),
        duration_seconds=_ms_to_seconds(payload.get("durationMilliseconds")),
        segments=[_map_segment(i, phrase) for i, phrase in enumerate(phrases)],
        words=[_map_word(word, phrase) for phrase in phrases for word in phrase.get("words", [])],
        model=model,
        transcribed_at=datetime.now(timezone.utc),
        usage=payload.get("usage"),
    )


def _map_segment(index: int, phrase: dict[str, Any]) -> TranscriptSegment:
    start, end = _time_range(phrase)
    return TranscriptSegment(
        id=f"seg_{index}",
        text=phrase.get("text", ""),
        start=start,
        end=end,
        speaker=_speaker_label(phrase.get("speaker")),
    )


def _map_word(word: dict[str, Any], phrase: dict[str, Any]) -> TranscriptWord:
    start, end = _time_range(word)
    return TranscriptWord(
        text=word.get("text", ""),
        start=start,
        end=end,
        speaker=_speaker_label(word.get("speaker", phrase.get("speaker"))),
        confidence=word.get("confidence"),
    )


def _time_range(item: dict[str, Any]) -> tuple[float | None, float | None]:
    offset_ms = item.get("offsetMilliseconds")
    duration_ms = item.get("durationMilliseconds")
    end_ms = offset_ms + duration_ms if offset_ms is not None and duration_ms is not None else None
    return _ms_to_seconds(offset_ms), _ms_to_seconds(end_ms)


def _ms_to_seconds(milliseconds: float | None) -> float | None:
    return None if milliseconds is None else milliseconds / 1000


def _speaker_label(speaker: Any) -> str | None:
    return None if speaker is None else str(speaker)
