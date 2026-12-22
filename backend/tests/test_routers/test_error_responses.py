"""How /api/info and /api/download answer each failure of the service."""

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.youtube import (
    AgeRestrictedError,
    BotCheckError,
    FormatUnavailableError,
    LiveStreamError,
    ServiceBusyError,
    UnsupportedURLError,
    VideoNotFoundError,
    YouTubeError,
)

UPSTREAM_TEXT = "ERROR: [youtube] x: upstream text from /tmp/secret-path"

SHARED = [
    (FormatUnavailableError, 400, "format_unavailable"),
    (UnsupportedURLError, 400, "unsupported_url"),
    (LiveStreamError, 400, "live_stream"),
    (AgeRestrictedError, 403, "age_restricted"),
    (VideoNotFoundError, 404, "not_found"),
    (ServiceBusyError, 503, "busy"),
    (BotCheckError, 503, "bot_check"),
]
CASES = [
    *(("/api/info", *case) for case in SHARED),
    ("/api/info", YouTubeError, 500, "extraction_error"),
    *(("/api/download", *case) for case in SHARED),
    ("/api/download", YouTubeError, 500, "download_error"),
]


def _failing_response(
    monkeypatch: pytest.MonkeyPatch, path: str, error: type[YouTubeError], *, debug: str
):
    def extract(_url):
        raise error(UPSTREAM_TEXT)

    # A generator, like the real one: it fails on the first next().
    def stream(*_args, **_kwargs):
        raise error(UPSTREAM_TEXT)
        yield b""  # pragma: no cover

    monkeypatch.setattr("app.routers.info.extract_video_info", extract)
    monkeypatch.setattr("app.routers.download.stream_download", stream)
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://example.com")
    monkeypatch.setenv("DEBUG", debug)
    return TestClient(create_app()).get(
        path, params={"url": "https://youtu.be/dQw4w9WgXcQ"}
    )


@pytest.mark.parametrize(("path", "error", "status", "code"), CASES)
def test_each_failure_has_its_own_status_and_hides_the_upstream_text(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    error: type[YouTubeError],
    status: int,
    code: str,
) -> None:
    response = _failing_response(monkeypatch, path, error, debug="false")

    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert "secret-path" not in response.text


@pytest.mark.parametrize("path", ["/api/info", "/api/download"])
def test_debug_mode_shows_the_upstream_text(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    response = _failing_response(monkeypatch, path, YouTubeError, debug="true")

    assert response.json()["error"]["message"] == UPSTREAM_TEXT
