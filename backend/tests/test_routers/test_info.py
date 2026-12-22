"""Tests for the video info and format listing API endpoints."""

import asyncio
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.schemas.video import VideoInfo


class TestGetInfo:
    @patch("app.routers.info.extract_video_info")
    def test_get_info_with_video_url_returns_video_metadata(
        self, mock_extract: MagicMock, client
    ) -> None:
        mock_extract.return_value = VideoInfo(
            video_id="test123",
            title="Test Video",
            thumbnail="https://example.com/thumb.jpg",
            duration=120,
            uploader="Test Channel",
            formats=[],
        )

        response = client.get(
            "/api/info",
            params={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["video_id"] == "test123"
        assert data["title"] == "Test Video"

    @patch("app.routers.info.extract_video_info")
    def test_get_info_with_invalid_url_returns_400(
        self, mock_extract: MagicMock, client
    ) -> None:
        from app.services.youtube import InvalidURLError

        mock_extract.side_effect = InvalidURLError("URL must be a valid YouTube URL.")

        response = client.get(
            "/api/info",
            params={"url": "https://example.com/video"},
        )

        assert response.status_code == 400
        data = response.json()
        assert data["error"]["code"] == "invalid_url"

    @patch("app.routers.info.extract_playlist_info")
    def test_get_info_with_playlist_url_returns_playlist_metadata(
        self, mock_extract: MagicMock, client
    ) -> None:
        from app.schemas.video import PlaylistInfo

        mock_extract.return_value = PlaylistInfo(
            playlist_id="PLtest",
            title="Test Playlist",
            uploader="Creator",
            video_count=0,
            entries=[],
        )

        response = client.get(
            "/api/info",
            params={"url": "https://www.youtube.com/playlist?list=PLtest"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["playlist_id"] == "PLtest"


class TestEventLoopIsNotBlocked:
    """yt-dlp extraction must not run on the event loop thread."""

    @patch("app.routers.info.extract_video_info")
    def test_extraction_runs_off_the_event_loop(
        self, mock_extract: MagicMock, client: TestClient
    ) -> None:
        # asyncio.get_running_loop() only succeeds on the thread that
        # runs the loop. If get_info were `async def`, the blocking
        # extraction would execute there and freeze every other
        # request; as a sync endpoint FastAPI offloads it to a worker.
        observed: dict[str, bool] = {}

        def record_execution_context(url: str) -> VideoInfo:
            try:
                asyncio.get_running_loop()
                observed["on_event_loop"] = True
            except RuntimeError:
                observed["on_event_loop"] = False
            return VideoInfo(
                video_id="test",
                title="Test",
                thumbnail="",
                duration=10,
                uploader="x",
                formats=[],
            )

        mock_extract.side_effect = record_execution_context

        response = client.get(
            "/api/info",
            params={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
        )

        assert response.status_code == 200
        assert observed["on_event_loop"] is False


class TestRateLimit:
    @patch("app.routers.info.extract_video_info")
    def test_returns_429_after_info_limit_exceeded(
        self, mock_extract: MagicMock, client
    ) -> None:
        mock_extract.return_value = VideoInfo(
            video_id="test",
            title="Test",
            thumbnail="",
            duration=10,
            uploader="x",
            formats=[],
        )

        # Limit is 30/minute. Drive past it from a single client.
        last_response = None
        for _ in range(31):
            last_response = client.get(
                "/api/info",
                params={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            )
            if last_response.status_code == 429:
                break

        assert last_response is not None
        assert last_response.status_code == 429
        assert last_response.json()["error"]["code"] == "rate_limited"

    @patch("app.routers.info.extract_video_info")
    def test_429_tells_the_client_when_to_retry(
        self, mock_extract: MagicMock, client: TestClient
    ) -> None:
        mock_extract.return_value = VideoInfo(
            video_id="test",
            title="Test",
            thumbnail="",
            duration=10,
            uploader="x",
            formats=[],
        )

        last_response = None
        for _ in range(31):
            last_response = client.get(
                "/api/info",
                params={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            )
            if last_response.status_code == 429:
                break

        assert last_response is not None
        assert last_response.status_code == 429
        assert last_response.headers["retry-after"] == "60"
