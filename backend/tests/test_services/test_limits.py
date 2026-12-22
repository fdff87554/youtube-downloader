"""The limits that keep a few visitors from taking up the whole service."""

import json
from unittest.mock import patch

import pytest
import yt_dlp

from app.services.youtube import LiveStreamError, extract_video_info
from tests.test_services.test_youtube_pipe import _python

WATCH_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
DOWNLOAD = {"url": WATCH_URL}


class TestLiveStreamsAreRefused:
    """A live stream has no end, so neither would its download."""

    INFO = {"id": "x", "title": "t", "is_live": True}

    @pytest.mark.parametrize("fmt", ["mp4", "mp3"])
    def test_by_the_download(self, client, fmt: str) -> None:
        resolved = _python(f"print({json.dumps(json.dumps(self.INFO))})")

        with (
            patch("app.services.youtube._build_info_command", return_value=resolved),
            patch("app.services.youtube._stream_through_ffmpeg") as pipeline,
        ):
            response = client.get("/api/download", params=DOWNLOAD | {"fmt": fmt})

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "live_stream"
        pipeline.assert_not_called()

    def test_by_the_lookup(self) -> None:
        with (
            patch.object(yt_dlp.YoutubeDL, "extract_info", return_value=self.INFO),
            pytest.raises(LiveStreamError),
        ):
            extract_video_info(WATCH_URL)

    def test_a_finished_one_is_not(self) -> None:
        info = self.INFO | {"is_live": False, "was_live": True}

        with patch.object(yt_dlp.YoutubeDL, "extract_info", return_value=info):
            assert extract_video_info(WATCH_URL).title == "t"
