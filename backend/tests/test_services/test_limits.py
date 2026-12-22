"""The limits that keep a few visitors from taking up the whole service."""

import json
import pathlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest
import yt_dlp

from app.services import youtube
from app.services.youtube import (
    DownloadProcesses,
    DownloadTimeoutError,
    LiveStreamError,
    ServiceBusyError,
    YouTubeError,
    _positive_int_from_env,
    _stream_through_ffmpeg,
    begin_download,
    extract_playlist_info,
    extract_video_info,
    stream_download,
)
from tests.test_services.test_youtube_pipe import _passthrough, _python

WATCH_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
DOWNLOAD = {"url": WATCH_URL}


@pytest.fixture()
def one_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(youtube, "_download_slots", threading.BoundedSemaphore(1))


@pytest.mark.usefixtures("one_slot")
class TestDownloadSlots:
    def test_a_download_beyond_the_limit_is_refused(self, client) -> None:
        running = begin_download()

        refused = client.get("/api/download", params=DOWNLOAD)

        running.close()
        assert refused.status_code == 503
        assert refused.json()["error"]["code"] == "busy"

    def test_a_finished_download_frees_its_slot(self, client) -> None:
        with patch(
            "app.routers.download.stream_download",
            side_effect=lambda *_args, **_kwargs: iter([b"data"]),
        ):
            statuses = [
                client.get("/api/download", params=DOWNLOAD).status_code
                for _ in range(2)
            ]

        assert statuses == [200, 200]

    def test_a_download_that_never_starts_frees_its_slot(self, client) -> None:
        def failing(*_args, **_kwargs):
            raise YouTubeError("yt-dlp failed")
            yield b""  # pragma: no cover - generator marker

        with patch("app.routers.download.stream_download", failing):
            statuses = [
                client.get("/api/download", params=DOWNLOAD).status_code
                for _ in range(2)
            ]

        assert statuses == [500, 500]

    def test_closing_twice_frees_one_slot(self) -> None:
        processes = begin_download()

        processes.close()
        processes.close()  # a BoundedSemaphore raises on one release too many

        begin_download().close()

    def test_the_slot_is_free_only_once_the_processes_are_gone(self) -> None:
        order: list[str] = []
        processes = DownloadProcesses(on_close=lambda: order.append("slot"))

        with patch.object(
            processes, "_finalize_entries", lambda: order.append("processes")
        ):
            processes.close()

        assert order == ["processes", "slot"]


class TestLookupsTakeTurns:
    """Resolving a video peaks at about 300 MiB, so two never overlap."""

    @staticmethod
    def _lookup(seconds: float, running: list[int], peak: list[int]):
        def extract_info(_ydl, _url: str, **_kwargs) -> dict[str, object]:
            running.append(1)
            peak.append(len(running))
            time.sleep(seconds)
            running.pop()
            return {"id": "x", "title": "t"}

        return patch.object(yt_dlp.YoutubeDL, "extract_info", extract_info)

    def test_simultaneous_lookups_run_one_after_the_other(self) -> None:
        running: list[int] = []
        peak: list[int] = []

        with self._lookup(0.05, running, peak), ThreadPoolExecutor(4) as pool:
            titles = [i.title for i in pool.map(extract_video_info, [WATCH_URL] * 4)]

        assert titles == ["t"] * 4
        assert max(peak) == 1

    @pytest.mark.parametrize(
        "resolve",
        [
            extract_video_info,
            extract_playlist_info,
            lambda url: next(stream_download(url)),
        ],
        ids=["video", "playlist", "download"],
    )
    def test_one_that_waits_too_long_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, resolve
    ) -> None:
        monkeypatch.setattr(youtube, "LOOKUP_WAIT", 0.05)
        monkeypatch.setattr(youtube, "_lookup_queue", threading.BoundedSemaphore(2))

        with (
            youtube._one_lookup_at_a_time(),
            patch("app.services.youtube.subprocess.Popen") as popen,
        ):
            # Twice: the first must have given its place in the queue back.
            for _ in range(2):
                with pytest.raises(ServiceBusyError, match="in time"):
                    resolve(WATCH_URL)

        popen.assert_not_called()

    def test_a_full_queue_refuses_without_waiting(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(youtube, "_lookup_queue", threading.BoundedSemaphore(1))

        with youtube._one_lookup_at_a_time():
            started = time.monotonic()
            with pytest.raises(ServiceBusyError):
                extract_video_info(WATCH_URL)

        assert time.monotonic() - started < 1

    def test_a_failed_lookup_does_not_block_the_next(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(youtube, "LOOKUP_WAIT", 0.05)
        monkeypatch.setattr(youtube, "_lookup_queue", threading.BoundedSemaphore(1))
        failure = yt_dlp.utils.DownloadError("ERROR: something broke")

        with patch.object(yt_dlp.YoutubeDL, "extract_info", side_effect=failure):
            for _ in range(2):
                with pytest.raises(YouTubeError) as raised:
                    extract_video_info(WATCH_URL)
                assert raised.type is not ServiceBusyError

    def test_one_that_hangs_loses_its_turn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(youtube, "LOOKUP_TURN", 0.05)
        monkeypatch.setattr(youtube, "LOOKUP_WAIT", 5)
        monkeypatch.setattr(youtube, "_lookup_queue", threading.BoundedSemaphore(2))

        # The first one hangs until after the second one is done.
        with youtube._one_lookup_at_a_time(), youtube._one_lookup_at_a_time():
            pass
        # Ending late gives nothing back twice: a BoundedSemaphore raises.
        with youtube._one_lookup_at_a_time():
            pass

    def test_one_that_hangs_still_counts_towards_the_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(youtube, "LOOKUP_TURN", 0.05)
        monkeypatch.setattr(youtube, "_lookup_queue", threading.BoundedSemaphore(1))

        with youtube._one_lookup_at_a_time():
            with youtube._lookup_slot:  # its turn is over
                pass
            with pytest.raises(ServiceBusyError, match="waiting"):
                extract_video_info(WATCH_URL)


class TestLiveStreamsAreRefused:
    """A live stream has no end, so neither would its download."""

    INFO = {"id": "x", "title": "t", "live_status": "is_live"}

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

    @pytest.mark.parametrize("status", ["is_live", "post_live"])
    def test_by_the_lookup(self, status: str) -> None:
        info = self.INFO | {"live_status": status}

        with (
            patch.object(yt_dlp.YoutubeDL, "extract_info", return_value=info),
            pytest.raises(LiveStreamError),
        ):
            extract_video_info(WATCH_URL)

    def test_a_finished_one_is_not(self) -> None:
        info = self.INFO | {"live_status": "was_live"}

        with patch.object(yt_dlp.YoutubeDL, "extract_info", return_value=info):
            assert extract_video_info(WATCH_URL).title == "t"


class TestTimeLimit:
    def test_running_out_of_time_is_a_failure_not_the_end_of_the_file(
        self, tmp_path: pathlib.Path
    ) -> None:
        endless = _python(
            "import sys, time\nprint('x' * 65536 * 3, flush=True)\ntime.sleep(20)\n"
        )
        processes = DownloadProcesses()
        stream = _stream_through_ffmpeg([endless], _passthrough, processes=processes)
        next(stream)

        processes.expire_after(0.05)

        with pytest.raises(DownloadTimeoutError):
            for _ in stream:
                pass

    def test_running_out_of_time_does_not_hide_a_failure(self) -> None:
        # The limit runs out right after the pipeline failed, while the
        # failure is being handled.
        class ExpiresWhenAsked(DownloadProcesses):
            @property
            def expired(self) -> bool:
                before = self._expired
                self._expire()
                return before

        failing = _python(
            "import sys\n"
            "print('x' * 65536 * 3, flush=True)\n"
            "sys.exit('ERROR: broken')\n"
        )
        stream = _stream_through_ffmpeg(
            [failing], _passthrough, processes=ExpiresWhenAsked()
        )

        with pytest.raises(YouTubeError):
            for _ in stream:
                pass

    @pytest.mark.usefixtures("one_slot")
    def test_the_slot_is_freed_even_if_nobody_reads_the_download(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(youtube, "DOWNLOAD_TIME_LIMIT", 0.05)
        abandoned = begin_download()

        abandoned._timer.join(timeout=5)

        assert abandoned.expired
        monkeypatch.setattr(youtube, "DOWNLOAD_TIME_LIMIT", 60)
        begin_download().close()

    def test_a_download_that_just_ended_does_not_expire(self) -> None:
        processes = DownloadProcesses()

        processes.close()
        processes._expire()

        assert not processes.expired

    def test_the_timer_does_not_outlive_the_download(self) -> None:
        processes = DownloadProcesses()
        processes.expire_after(60)
        timer = processes._timer

        processes.close()

        timer.join(timeout=5)
        assert not timer.is_alive()


class TestSettings:
    @pytest.mark.parametrize(("raw", "expected"), [(None, 4), ("", 4), (" 8 ", 8)])
    def test_a_number_or_nothing_is_accepted(
        self, monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: int
    ) -> None:
        monkeypatch.delenv("SOME_LIMIT", raising=False)
        if raw is not None:
            monkeypatch.setenv("SOME_LIMIT", raw)

        assert _positive_int_from_env("SOME_LIMIT", 4) == expected

    @pytest.mark.parametrize("raw", ["0", "-1", "1.5", "many"])
    def test_anything_else_stops_the_service_from_starting(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        monkeypatch.setenv("SOME_LIMIT", raw)

        with pytest.raises(RuntimeError, match="SOME_LIMIT"):
            _positive_int_from_env("SOME_LIMIT", 4)


@pytest.mark.usefixtures("one_slot")
def test_no_slot_is_lost_when_the_timer_cannot_start() -> None:
    timer = MagicMock()
    timer.return_value.start.side_effect = RuntimeError("can't start new thread")

    with (
        patch("app.services.youtube.threading.Timer", timer),
        pytest.raises(RuntimeError),
    ):
        begin_download()

    begin_download().close()
