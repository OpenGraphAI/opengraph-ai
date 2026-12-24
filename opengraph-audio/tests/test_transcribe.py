import hashlib
import json
from pathlib import Path

import httpx
import pytest

from opengraph_audio import transcribe
from opengraph_audio.transcribe import TranscriptionError, transcribe_audio

AUDIO_BYTES = b"RIFF fake wav bytes"
SECRET_KEY = "super-secret-key"
ENDPOINT = "https://example.cognitiveservices.azure.com"

VERBOSE_RESPONSE = {
    "durationMilliseconds": 3200,
    "combinedPhrases": [{"text": "Good morning. Morning, Sam."}],
    "phrases": [
        {
            "offsetMilliseconds": 0,
            "durationMilliseconds": 1100,
            "text": "Good morning.",
            "locale": "en-US",
            "confidence": 0.93,
            "speaker": 1,
            "words": [
                {"text": "Good", "offsetMilliseconds": 0, "durationMilliseconds": 400},
                {"text": "morning.", "offsetMilliseconds": 400, "durationMilliseconds": 700},
            ],
        },
        {
            "offsetMilliseconds": 1400,
            "durationMilliseconds": 1800,
            "text": "Morning, Sam.",
            "locale": "en-US",
            "confidence": 0.88,
            "speaker": 2,
            "words": [
                {"text": "Morning,", "offsetMilliseconds": 1400, "durationMilliseconds": 600,
                 "confidence": 0.91},
                {"text": "Sam.", "offsetMilliseconds": 2100, "durationMilliseconds": 1100},
            ],
        },
    ],
    "usage": {"audioSeconds": 3.2},
}


@pytest.fixture(autouse=True)
def azure_env(monkeypatch):
    monkeypatch.setenv("AZURE_SPEECH_KEY", SECRET_KEY)
    monkeypatch.setenv("AZURE_SPEECH_ENDPOINT", ENDPOINT + "/")
    monkeypatch.delenv("OPENGRAPH_AUDIO_MODEL", raising=False)


@pytest.fixture
def audio_file(tmp_path):
    path = tmp_path / "standup.wav"
    path.write_bytes(AUDIO_BYTES)
    return path


def _client(status_code: int, payload: dict | str, requests: list[httpx.Request]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if isinstance(payload, str):
            return httpx.Response(status_code, text=payload)
        return httpx.Response(status_code, json=payload)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _multipart_definition(request: httpx.Request) -> dict:
    body = request.read().decode("latin-1")
    raw = body.split('name="definition"', 1)[1].split("\r\n\r\n", 1)[1].split("\r\n--", 1)[0]
    return json.loads(raw)


def test_verbose_response_maps_to_transcript(audio_file):
    requests: list[httpx.Request] = []

    transcript = transcribe_audio(audio_file, language="en", client=_client(200, VERBOSE_RESPONSE, requests))

    request = requests[0]
    assert str(request.url) == f"{ENDPOINT}/speechtotext/transcriptions:transcribe?api-version=2025-10-15"
    assert request.headers["Ocp-Apim-Subscription-Key"] == SECRET_KEY
    assert request.headers["content-type"].startswith("multipart/form-data")
    assert _multipart_definition(request) == {
        "enhancedMode": {"enabled": True, "model": "MAI-Transcribe-2", "modelOptions": {"timestamps": "word"}},
        "locales": ["en"],
    }

    assert transcript.text == "Good morning. Morning, Sam."
    assert transcript.language == "en"
    assert transcript.duration_seconds == 3.2
    assert transcript.model == "MAI-Transcribe-2"
    assert transcript.usage == {"audioSeconds": 3.2}
    assert transcript.transcribed_at.utcoffset().total_seconds() == 0

    assert [(s.id, s.text, s.start, s.end, s.speaker) for s in transcript.segments] == [
        ("seg_0", "Good morning.", 0.0, 1.1, "1"),
        ("seg_1", "Morning, Sam.", 1.4, 3.2, "2"),
    ]
    assert [(w.text, w.start, w.end, w.speaker, w.confidence) for w in transcript.words] == [
        ("Good", 0.0, 0.4, "1", None),
        ("morning.", 0.4, 1.1, "1", None),
        ("Morning,", 1.4, 2.0, "2", 0.91),
        ("Sam.", 2.1, 3.2, "2", None),
    ]

    assert transcript.source.filename == "standup.wav"
    assert transcript.source.format == "wav"
    assert transcript.source.size_bytes == len(AUDIO_BYTES)
    assert transcript.source.sha256 == hashlib.sha256(AUDIO_BYTES).hexdigest()


def test_text_only_response_leaves_metadata_empty(audio_file, monkeypatch):
    monkeypatch.setenv("OPENGRAPH_AUDIO_MODEL", "MAI-Transcribe-2.5")
    requests: list[httpx.Request] = []
    payload = {"combinedPhrases": [{"text": "Hello there."}]}

    transcript = transcribe_audio(audio_file, client=_client(200, payload, requests))

    assert "locales" not in _multipart_definition(requests[0])
    assert transcript.text == "Hello there."
    assert transcript.model == "MAI-Transcribe-2.5"
    assert transcript.language is None
    assert transcript.duration_seconds is None
    assert transcript.segments == []
    assert transcript.words == []
    assert transcript.usage is None


def test_model_argument_overrides_environment(audio_file, monkeypatch):
    monkeypatch.setenv("OPENGRAPH_AUDIO_MODEL", "MAI-Transcribe-2.5")
    requests: list[httpx.Request] = []
    payload = {"combinedPhrases": [{"text": "Hi."}]}

    transcript = transcribe_audio(audio_file, model="custom-model", client=_client(200, payload, requests))

    assert transcript.model == "custom-model"
    assert _multipart_definition(requests[0])["enhancedMode"]["model"] == "custom-model"


def test_api_error_raises_without_exposing_key(audio_file):
    client = _client(401, '{"error": {"code": "Unauthorized"}}', [])

    with pytest.raises(TranscriptionError, match="HTTP 401") as exc_info:
        transcribe_audio(audio_file, client=client)

    assert "Unauthorized" in str(exc_info.value)
    assert SECRET_KEY not in str(exc_info.value)


def test_empty_text_raises(audio_file):
    client = _client(200, {"combinedPhrases": [{"text": "  "}], "phrases": []}, [])

    with pytest.raises(TranscriptionError, match="no transcript text"):
        transcribe_audio(audio_file, client=client)


def test_oversized_file_rejected_before_request(tmp_path, monkeypatch):
    monkeypatch.setattr(transcribe, "MAX_FILE_SIZE_BYTES", 10)
    path = tmp_path / "long.mp3"
    path.write_bytes(b"x" * 11)
    requests: list[httpx.Request] = []

    with pytest.raises(TranscriptionError, match="11 bytes; the limit is 10 bytes"):
        transcribe_audio(path, client=_client(200, VERBOSE_RESPONSE, requests))

    assert requests == []


def test_unsupported_format_rejected(tmp_path):
    path = tmp_path / "clip.aac"
    path.write_bytes(AUDIO_BYTES)

    with pytest.raises(TranscriptionError, match="Unsupported audio format 'aac'"):
        transcribe_audio(path, client=_client(200, VERBOSE_RESPONSE, []))


def test_missing_file_rejected(tmp_path):
    with pytest.raises(TranscriptionError, match="not found"):
        transcribe_audio(tmp_path / "missing.wav", client=_client(200, VERBOSE_RESPONSE, []))


def test_missing_credentials_rejected(audio_file, monkeypatch):
    monkeypatch.delenv("AZURE_SPEECH_KEY")

    with pytest.raises(TranscriptionError, match="AZURE_SPEECH_KEY"):
        transcribe_audio(audio_file, client=_client(200, VERBOSE_RESPONSE, []))


def test_detected_locale_used_when_no_language_requested(audio_file):
    transcript = transcribe_audio(audio_file, client=_client(200, VERBOSE_RESPONSE, []))

    assert transcript.language == "en-US"


def test_missing_credentials_rejected_before_reading_audio(audio_file, monkeypatch):
    monkeypatch.delenv("AZURE_SPEECH_ENDPOINT")
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("audio was read"))

    with pytest.raises(TranscriptionError, match="AZURE_SPEECH_ENDPOINT"):
        transcribe_audio(audio_file, client=_client(200, VERBOSE_RESPONSE, []))


def test_network_failure_raises_transcription_error(audio_file):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))

    with pytest.raises(TranscriptionError, match="request failed: ConnectError: connection refused"):
        transcribe_audio(audio_file, client=client)


def test_invalid_endpoint_raises_transcription_error(audio_file, monkeypatch):
    monkeypatch.setenv("AZURE_SPEECH_ENDPOINT", "https://example.com:not-a-port")

    with pytest.raises(TranscriptionError, match="request failed: InvalidURL"):
        transcribe_audio(audio_file, client=_client(200, VERBOSE_RESPONSE, []))


def test_non_json_response_raises(audio_file):
    client = _client(200, "<html>gateway</html>", [])

    with pytest.raises(TranscriptionError, match="non-JSON response"):
        transcribe_audio(audio_file, client=client)


def test_non_object_json_response_raises(audio_file):
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=["x"])))

    with pytest.raises(TranscriptionError, match="not an object"):
        transcribe_audio(audio_file, client=client)


def test_invalid_response_values_raise_transcription_error(audio_file):
    payload = {
        "combinedPhrases": [{"text": "Hi."}],
        "phrases": [{"text": "Hi.", "words": [{"text": "Hi.", "confidence": 1.5}]}],
    }

    with pytest.raises(TranscriptionError, match="invalid transcript"):
        transcribe_audio(audio_file, client=_client(200, payload, []))


def test_api_error_redacts_key_echoed_in_body(audio_file):
    body = f'{{"error": "Invalid key {SECRET_KEY}"}}'

    with pytest.raises(TranscriptionError, match="HTTP 401") as exc_info:
        transcribe_audio(audio_file, client=_client(401, body, []))

    assert SECRET_KEY not in str(exc_info.value)
    assert "Invalid key [REDACTED]" in str(exc_info.value)


def test_api_error_redacts_key_before_truncating(audio_file):
    body = "x" * (transcribe.MAX_ERROR_BODY_CHARS - 4) + SECRET_KEY

    with pytest.raises(TranscriptionError, match="HTTP 500") as exc_info:
        transcribe_audio(audio_file, client=_client(500, body, []))

    assert SECRET_KEY[:4] not in str(exc_info.value)
