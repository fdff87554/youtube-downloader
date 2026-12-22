"""Unit tests for the YouTube service layer."""

import io
import logging
import signal
from collections import deque
from collections.abc import Callable
from importlib import metadata
from unittest.mock import MagicMock, patch

import pytest
import yt_dlp.utils

from app.services.youtube import (
    AgeRestrictedError,
    BotCheckError,
    DownloadProcesses,
    FormatUnavailableError,
    InvalidURLError,
    UnsupportedURLError,
    VideoNotFoundError,
    YouTubeError,
    _base_opts,
    _build_audio_command,
    _build_info_command,
    _build_video_commands,
    _drain_stderr,
    _finalize_process,
    _kill_process_group,
    _raise_from_subprocess_failure,
    _resolve_video_format,
    _YtDlpLogger,
    build_download_filename,
    extract_playlist_info,
    extract_video_info,
    normalize_youtube_url,
    stream_download,
    validate_youtube_url,
)

WATCH_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
VIDEO_URLS = [
    WATCH_URL,
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLtest123456789",
    "https://www.youtube.com/watch_popup?v=dQw4w9WgXcQ",
    "https://www.youtube.com/watch.php?v=dQw4w9WgXcQ",
    "https://www.youtube.com/movie?v=dQw4w9WgXcQ",
    "https://www.youtube.com/?v=dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ",
    # What YouTube's own share button produces from a playlist.
    "https://youtu.be/dQw4w9WgXcQ?list=PLrAXtmErZgOeiKm4sgNOknGvNjby9efdf",
    "https://www.youtube.com/shorts/dQw4w9WgXcQ",
    "https://www.youtube.com/live/dQw4w9WgXcQ",
    "https://www.youtube.com/embed/dQw4w9WgXcQ",
    "https://www.youtube.com/e/dQw4w9WgXcQ",
    "https://www.youtube.com/v/dQw4w9WgXcQ",
    "https://www.youtube.com/clip/UgkxABC123",
]


def _permitted_extractors_for(url: str) -> list[str]:
    """Extractor names that both match `url` and pass the allow-list.

    Mirrors what YoutubeDL does at construction time: the configured
    patterns are regexes matched against lowercased extractor names.
    """
    from yt_dlp.extractor import gen_extractor_classes
    from yt_dlp.utils import orderedSet_from_options

    from app.services.youtube import ALLOWED_EXTRACTORS

    all_ies = {ie.IE_NAME.lower(): ie for ie in gen_extractor_classes()}
    permitted = set(
        orderedSet_from_options(
            list(ALLOWED_EXTRACTORS),
            {"all": list(all_ies), "default": list(all_ies)},
            use_regex=True,
        )
    )
    return [
        name for name, ie in all_ies.items() if name in permitted and ie.suitable(url)
    ]


# Each of these reaches a permitted yt-dlp extractor that goes on to
# resolve every video on the page.
COLLECTION_URLS = [
    "https://www.youtube.com/@SomeChannel",
    "https://www.youtube.com/@SomeChannel/videos",
    "https://www.youtube.com/channel/UCxxxxxxxxxxxxxxxxxxxxxx",
    "https://www.youtube.com/c/SomeChannel",
    "https://www.youtube.com/user/SomeChannel",
    "https://www.youtube.com/results?search_query=cats",
    "https://www.youtube.com/hashtag/cats",
    "https://www.youtube.com/feed/trending",
    "https://www.youtube.com/watch?list=PLtest123456789",
    "https://www.youtube.com/watch?v=&list=PLtest123456789",
    "https://www.youtube.com/embed/videoseries?list=PLtest123456789",
    "https://www.youtube.com/",
    "https://youtu.be/",
]


class TestValidateYoutubeUrl:
    def test_valid_youtube_url_accepted(self) -> None:
        validate_youtube_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_valid_youtu_be_url_accepted(self) -> None:
        validate_youtube_url("https://youtu.be/dQw4w9WgXcQ")

    def test_valid_mobile_url_accepted(self) -> None:
        validate_youtube_url("https://m.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_uppercase_host_accepted(self) -> None:
        # Host and scheme are case-insensitive, and URLs get pasted in
        # with whatever casing their source used.
        validate_youtube_url("https://WWW.YouTube.com/watch?v=dQw4w9WgXcQ")
        validate_youtube_url("HTTPS://YOUTU.BE/dQw4w9WgXcQ")

    def test_non_youtube_url_raises_error(self) -> None:
        with pytest.raises(InvalidURLError, match="valid YouTube URL"):
            validate_youtube_url("https://vimeo.com/12345")

    def test_lookalike_hosts_still_rejected(self) -> None:
        # The "/" after the host is what rejects these; the
        # case-insensitive flag must not widen the pattern.
        for url in (
            "https://youtube.com@evil.com/watch?v=x",
            "https://youtube.com.evil.com/watch?v=x",
            "https://notyoutube.com/watch?v=x",
            "https://YOUTUBE.COM.EVIL.COM/watch?v=x",
        ):
            with pytest.raises(InvalidURLError):
                validate_youtube_url(url)

    def test_empty_string_raises_error(self) -> None:
        with pytest.raises(InvalidURLError):
            validate_youtube_url("")

    def test_plain_text_raises_error(self) -> None:
        with pytest.raises(InvalidURLError):
            validate_youtube_url("not a url at all")


class TestNormalizeYoutubeUrl:
    """Casing yt-dlp rejects must be fixed before it sees the URL."""

    @pytest.mark.parametrize("url", [url for url in VIDEO_URLS if "/clip/" not in url])
    @pytest.mark.parametrize("extra", ["", "list=PLtest123456789"])
    def test_every_video_form_becomes_the_same_watch_url(
        self, url: str, extra: str
    ) -> None:
        url = f"{url}{'&' if '?' in url else '?'}{extra}"

        assert normalize_youtube_url(url) == WATCH_URL

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("HTTPS://www.youtube.com/watch?v=dQw4w9WgXcQ", WATCH_URL),
            ("https://YOUTU.BE/dQw4w9WgXcQ", WATCH_URL),
            ("https://M.YouTube.com/shorts/dQw4w9WgXcQ", WATCH_URL),
            # IDs are case-sensitive; touching them would make this a 404.
            (
                "HTTPS://WWW.YouTube.com/playlist?list=PLabcDEF",
                "https://www.youtube.com/playlist?list=PLabcDEF",
            ),
            (
                "https://WWW.YouTube.com/clip/UgkxABC123",
                "https://www.youtube.com/clip/UgkxABC123",
            ),
        ],
    )
    def test_casing_is_ignored_except_in_ids(self, raw: str, expected: str) -> None:
        assert normalize_youtube_url(raw) == expected

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.youtube.com/watch#!v=dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=YE7VzlLtp-4#/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=x&v=dQw4w9WgXcQ",
            # Pasted or tracked badly, and common enough.
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ?si=abc",
            "https://www.youtube.com/watch?feature=share&amp;v=dQw4w9WgXcQ",
        ],
    )
    def test_an_odd_url_still_names_the_video_yt_dlp_would_pick(self, url: str) -> None:
        assert normalize_youtube_url(url) == WATCH_URL

    def test_a_mobile_clip_with_a_list_stays_a_clip(self) -> None:
        # yt-dlp reads this one as the playlist.
        url = "https://m.youtube.com/clip/UgkxABC123?list=PLtest123456789"

        normalized = normalize_youtube_url(url)

        assert _permitted_extractors_for(normalized) == ["youtube:clip"]

    def test_a_truncated_video_id_is_rejected(self) -> None:
        with pytest.raises(UnsupportedURLError):
            normalize_youtube_url("https://www.youtube.com/watch?v=dQw4w9")

    def test_rejects_non_youtube_url(self) -> None:
        with pytest.raises(InvalidURLError):
            normalize_youtube_url("https://vimeo.com/12345")

    @pytest.mark.parametrize(
        "url",
        [
            "https://YOUTUBE.COM.EVIL.COM/watch?v=dQw4w9WgXcQ",
            "https://youtube.com@evil.com/watch?v=dQw4w9WgXcQ",
            "http://169.254.169.254/latest/meta-data/",
        ],
    )
    def test_lookalike_hosts_are_still_rejected(self, url: str) -> None:
        with pytest.raises(InvalidURLError):
            normalize_youtube_url(url)

    @pytest.mark.parametrize("url", COLLECTION_URLS)
    def test_pages_listing_many_videos_are_rejected(self, url: str) -> None:
        with pytest.raises(UnsupportedURLError):
            normalize_youtube_url(url)


class TestRequestsAreBoundedToOneVideo:
    """The second layer, for a URL form the path check fails to foresee."""

    def test_only_the_first_entry_of_a_list_is_resolved(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The real YoutubeDL drives a stand-in for the page, so this fails
        # if yt-dlp stops honouring the option, not only if we drop it.
        resolved: list[str] = []

        def channel_page(ie, url):
            entries = (
                ie.url_result(f"https://www.youtube.com/watch?v={n:011d}", "Youtube")
                for n in range(50)
            )
            return ie.playlist_result(entries, "UCx", "A channel")

        def video(ie, url):
            resolved.append(url)
            fmt = {"url": "https://x.invalid/", "ext": "mp4"}
            return {"id": "x", "title": "t", "formats": [fmt]}

        extractors = yt_dlp.extractor.youtube
        monkeypatch.setattr(extractors.YoutubeTabIE, "_real_extract", channel_page)
        monkeypatch.setattr(extractors.YoutubeIE, "_real_extract", video)
        monkeypatch.setattr(
            "app.services.youtube.normalize_youtube_url", lambda url: url
        )

        extract_video_info("https://www.youtube.com/@SomeChannel")

        assert len(resolved) == 1

    def test_every_command_stops_after_one_entry(self) -> None:
        for cmd in (
            _build_info_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
            _build_audio_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ):
            assert cmd[cmd.index("--playlist-items") + 1] == "1"

    @pytest.mark.parametrize("fmt", ["mp4", "mp3"])
    def test_a_playlist_is_not_downloaded_as_a_whole(self, fmt: str) -> None:
        with (
            patch("app.services.youtube.subprocess.Popen") as popen,
            pytest.raises(UnsupportedURLError),
        ):
            next(stream_download("https://www.youtube.com/playlist?list=PLx", fmt))

        popen.assert_not_called()


class TestAVideoInsideAPlaylist:
    def test_the_video_is_returned_not_the_list(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # yt-dlp's real extractor selection decides this; only the pages
        # behind the extractors are stand-ins.
        def playlist_page(ie, url):
            return ie.playlist_result([], "PLtest123456789", "The list")

        def video_page(ie, url):
            return {"id": ie._match_id(url), "title": "The video", "url": url}

        extractors = yt_dlp.extractor.youtube
        for ie in (extractors.YoutubePlaylistIE, extractors.YoutubeTabIE):
            monkeypatch.setattr(ie, "_real_extract", playlist_page)
        monkeypatch.setattr(extractors.YoutubeIE, "_real_extract", video_page)

        info = extract_video_info(
            "https://www.youtube.com/embed/dQw4w9WgXcQ?list=PLtest123456789"
        )

        assert (info.video_id, info.title) == ("dQw4w9WgXcQ", "The video")


class TestExtractVideoInfo:
    @patch("app.services.youtube.yt_dlp.YoutubeDL")
    def test_returns_video_info_for_valid_video(self, mock_ydl_cls: MagicMock) -> None:
        # Arrange
        mock_info = {
            "id": "dQw4w9WgXcQ",
            "title": "Test Video",
            "thumbnail": "https://img.youtube.com/vi/dQw4w9WgXcQ/0.jpg",
            "duration": 212,
            "uploader": "Test Channel",
            "formats": [
                {
                    "format_id": "137",
                    "ext": "mp4",
                    "height": 1080,
                    "vcodec": "avc1",
                    "acodec": "none",
                    "filesize": 50000000,
                },
                {
                    "format_id": "140",
                    "ext": "m4a",
                    "height": None,
                    "vcodec": "none",
                    "acodec": "mp4a",
                    "filesize": 3000000,
                },
            ],
        }
        mock_ydl = MagicMock()
        mock_ydl.extract_info.return_value = mock_info
        mock_ydl.__enter__ = MagicMock(return_value=mock_ydl)
        mock_ydl.__exit__ = MagicMock(return_value=False)
        mock_ydl_cls.return_value = mock_ydl

        # Act
        result = extract_video_info("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

        # Assert
        assert result.video_id == "dQw4w9WgXcQ"
        assert result.title == "Test Video"
        assert result.duration == 212
        assert result.uploader == "Test Channel"
        assert len(result.formats) == 2

    @patch("app.services.youtube.yt_dlp.YoutubeDL")
    def test_returns_none_info_raises_not_found(self, mock_ydl_cls: MagicMock) -> None:
        mock_ydl = MagicMock()
        mock_ydl.extract_info.return_value = None
        mock_ydl.__enter__ = MagicMock(return_value=mock_ydl)
        mock_ydl.__exit__ = MagicMock(return_value=False)
        mock_ydl_cls.return_value = mock_ydl

        with pytest.raises(VideoNotFoundError):
            extract_video_info("https://www.youtube.com/watch?v=nonexistent")

    def test_non_youtube_url_raises_invalid(self) -> None:
        with pytest.raises(InvalidURLError):
            extract_video_info("https://example.com/video")


class TestExtractPlaylistInfo:
    @patch("app.services.youtube.yt_dlp.YoutubeDL")
    def test_rejects_playlist_above_size_limit(self, mock_ydl_cls: MagicMock) -> None:
        from app.services.youtube import MAX_PLAYLIST_SIZE, PlaylistTooLargeError

        mock_info = {
            "id": "PLhuge",
            "title": "Huge Playlist",
            "uploader": "Creator",
            "entries": [
                {"id": f"v{i}", "title": f"Video {i}", "duration": 60, "thumbnail": ""}
                for i in range(MAX_PLAYLIST_SIZE + 1)
            ],
        }
        mock_ydl = MagicMock()
        mock_ydl.extract_info.return_value = mock_info
        mock_ydl.__enter__ = MagicMock(return_value=mock_ydl)
        mock_ydl.__exit__ = MagicMock(return_value=False)
        mock_ydl_cls.return_value = mock_ydl

        with pytest.raises(PlaylistTooLargeError, match=str(MAX_PLAYLIST_SIZE)):
            extract_playlist_info("https://www.youtube.com/playlist?list=PLhuge")

    @patch("app.services.youtube.yt_dlp.YoutubeDL")
    def test_asks_ytdlp_to_stop_just_past_the_limit(
        self, mock_ydl_cls: MagicMock
    ) -> None:
        # Truncating at the source is what keeps an oversized playlist
        # from costing a full extraction before being rejected.
        from app.services.youtube import MAX_PLAYLIST_SIZE

        mock_ydl = MagicMock()
        mock_ydl.extract_info.return_value = {"id": "PL", "entries": []}
        mock_ydl.__enter__ = MagicMock(return_value=mock_ydl)
        mock_ydl.__exit__ = MagicMock(return_value=False)
        mock_ydl_cls.return_value = mock_ydl

        extract_playlist_info("https://www.youtube.com/playlist?list=PL")

        opts = mock_ydl_cls.call_args[0][0]
        assert opts["playlistend"] == MAX_PLAYLIST_SIZE + 1

    @patch("app.services.youtube.yt_dlp.YoutubeDL")
    def test_returns_playlist_with_entries(self, mock_ydl_cls: MagicMock) -> None:
        mock_info = {
            "id": "PLtest123",
            "title": "Test Playlist",
            "uploader": "Playlist Creator",
            "entries": [
                {
                    "id": "vid1",
                    "title": "First Video",
                    "duration": 100,
                    "thumbnail": "https://img.youtube.com/vi/vid1/0.jpg",
                },
                {
                    "id": "vid2",
                    "title": "Second Video",
                    "duration": 200,
                    "thumbnail": "https://img.youtube.com/vi/vid2/0.jpg",
                },
            ],
        }
        mock_ydl = MagicMock()
        mock_ydl.extract_info.return_value = mock_info
        mock_ydl.__enter__ = MagicMock(return_value=mock_ydl)
        mock_ydl.__exit__ = MagicMock(return_value=False)
        mock_ydl_cls.return_value = mock_ydl

        result = extract_playlist_info(
            "https://www.youtube.com/playlist?list=PLtest123"
        )

        assert result.playlist_id == "PLtest123"
        assert result.title == "Test Playlist"
        assert result.video_count == 2
        assert result.entries[0].video_id == "vid1"
        assert result.entries[1].title == "Second Video"

    @patch("app.services.youtube.yt_dlp.YoutubeDL")
    def test_skips_none_entries(self, mock_ydl_cls: MagicMock) -> None:
        mock_info = {
            "id": "PLtest",
            "title": "Test",
            "uploader": "Creator",
            "entries": [
                None,
                {
                    "id": "vid1",
                    "title": "Video",
                    "duration": 100,
                    "thumbnail": "https://example.com/thumb.jpg",
                },
            ],
        }
        mock_ydl = MagicMock()
        mock_ydl.extract_info.return_value = mock_info
        mock_ydl.__enter__ = MagicMock(return_value=mock_ydl)
        mock_ydl.__exit__ = MagicMock(return_value=False)
        mock_ydl_cls.return_value = mock_ydl

        result = extract_playlist_info("https://www.youtube.com/playlist?list=PLtest")

        assert result.video_count == 1


class TestBuildDownloadFilename:
    def test_returns_sanitized_filename(self) -> None:
        result = build_download_filename('Test: "Video" Title', "mp4")

        assert result == "Test_ _Video_ Title.mp4"
        assert '"' not in result
        assert ":" not in result

    def test_returns_mp3_extension_for_audio(self) -> None:
        result = build_download_filename("Audio Track", "mp3")

        assert result.endswith(".mp3")

    def test_fallback_filename_when_title_is_none(self) -> None:
        result = build_download_filename(None, "mp4")

        assert result == "download.mp4"

    def test_fallback_filename_when_title_is_empty(self) -> None:
        result = build_download_filename("", "mp4")

        assert result == "download.mp4"


class TestYtDlpWarningsAreAudible:
    """Before #110 the container reported "Signature solving failed" on every
    extraction and none of it reached the logs, because both paths silenced
    yt-dlp. The next such regression has to be hearable (#111).
    """

    def test_the_subprocess_path_keeps_quiet_but_not_no_warnings(self) -> None:
        # --quiet still suppresses progress and the file listing, which would
        # otherwise drown the stderr drainer. Only warnings are let through.
        cmd = _build_audio_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

        assert "--quiet" in cmd
        assert "--no-warnings" not in cmd

    def test_the_api_path_keeps_quiet_but_not_no_warnings(self) -> None:
        opts = _base_opts()

        assert opts["quiet"] is True
        assert "no_warnings" not in opts

    def test_the_api_path_routes_yt_dlp_through_the_logger(self) -> None:
        # Without this yt-dlp writes warnings to stderr itself, around the
        # structured logger rather than through it.
        assert isinstance(_base_opts()["logger"], _YtDlpLogger)


class TestYtDlpLoggerAdapter:
    def test_a_warning_reaches_the_logger_at_warning_level(self, caplog) -> None:
        with caplog.at_level(logging.WARNING, logger="app.services.youtube"):
            _YtDlpLogger(logging.getLogger("app.services.youtube")).warning(
                "Signature solving failed: Some formats may be missing."
            )

        assert len(caplog.records) == 1
        assert caplog.records[0].levelno == logging.WARNING
        assert "Signature solving failed" in caplog.records[0].getMessage()

    def test_debug_output_is_separated_from_info_by_its_prefix(self, caplog) -> None:
        # yt-dlp calls debug() for both, marking the former with "[debug] ".
        target = logging.getLogger("app.services.youtube")
        with caplog.at_level(logging.DEBUG, logger="app.services.youtube"):
            _YtDlpLogger(target).debug("[debug] Loading archive file")
            _YtDlpLogger(target).debug("Downloading webpage")

        assert [r.levelno for r in caplog.records] == [logging.DEBUG, logging.INFO]

    def test_remote_text_cannot_forge_a_log_line(self, caplog) -> None:
        # yt-dlp quotes the video title, which is remote-controlled; the
        # stderr path already neutralises it and this one has to match.
        target = logging.getLogger("app.services.youtube")
        with caplog.at_level(logging.WARNING, logger="app.services.youtube"):
            _YtDlpLogger(target).warning("title\u2028WARNING: forged\r\n\x1b[31m")

        message = caplog.records[0].getMessage()
        assert len(message.splitlines()) == 1, message
        assert "\u2028" not in message
        assert "\x1b" not in message


class TestCacheDisabled:
    def test_base_opts_disable_cachedir(self) -> None:
        assert _base_opts()["cachedir"] is False

    def test_info_command_passes_no_cache_dir(self) -> None:
        cmd = _build_info_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        assert "--no-cache-dir" in cmd

    def test_video_commands_pass_no_cache_dir(self) -> None:
        for cmd in _build_video_commands("best"):
            assert "--no-cache-dir" in cmd

    def test_audio_command_passes_no_cache_dir(self) -> None:
        cmd = _build_audio_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        assert "--no-cache-dir" in cmd


class TestConfigFilesIgnored:
    """A yt-dlp.conf on the host or in the image must never reach argv.

    It could re-enable --exec, an external downloader, a cookie file, or
    -P/-o, the last of which would write media to disk.
    """

    def test_info_command_ignores_config_files(self) -> None:
        cmd = _build_info_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        assert "--ignore-config" in cmd

    def test_video_commands_ignore_config_files(self) -> None:
        for cmd in _build_video_commands("best"):
            assert "--ignore-config" in cmd

    def test_audio_command_ignores_config_files(self) -> None:
        cmd = _build_audio_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        assert "--ignore-config" in cmd

    def test_ignore_config_precedes_every_other_option(self) -> None:
        # yt-dlp parses argv left to right, so the flag has to sit ahead of
        # anything a config file could contradict.
        for cmd in (
            _build_info_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
            *_build_video_commands("best"),
            _build_audio_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ):
            assert cmd[0] == "yt-dlp"
            assert cmd[1] == "--ignore-config"


class TestEveryCallSiteKeepsTheSharedLimits:
    """The shared options can be right while one caller drops or overrides them."""

    @pytest.mark.parametrize(
        ("entry_point", "url"),
        [
            (extract_video_info, WATCH_URL),
            (extract_playlist_info, "https://www.youtube.com/playlist?list=PLx"),
        ],
    )
    def test_on_the_python_api(
        self, entry_point: Callable[[str], object], url: str
    ) -> None:
        with patch("app.services.youtube.yt_dlp.YoutubeDL") as ydl_cls:
            extract_info = ydl_cls.return_value.__enter__.return_value.extract_info
            extract_info.return_value = {}
            entry_point(url)

        ydl_cls.assert_called_once()
        opts = ydl_cls.call_args.args[0]
        assert opts["allowed_extractors"] == ["youtube.*"]
        assert opts["socket_timeout"] == 30
        assert opts["cachedir"] is False
        assert isinstance(opts["logger"], _YtDlpLogger)
        assert not opts.get("no_warnings")
        # In-process yt-dlp would download to a file.
        assert extract_info.call_args.kwargs["download"] is False

    def test_on_the_command_line(self) -> None:
        for cmd in (
            _build_info_command(WATCH_URL),
            _build_audio_command(WATCH_URL),
            *(
                cmd
                for quality in ("best", "1080", "720", "480")
                for cmd in _build_video_commands(quality)
            ),
        ):
            assert cmd[cmd.index("--use-extractors") + 1] == "youtube.*"
            assert cmd[cmd.index("--socket-timeout") + 1] == "30"
            assert "--no-cache-dir" in cmd
            assert "--no-warnings" not in cmd


class TestFailureClassification:
    """Each upstream reason has to reach the error that matches it.

    Matched as substrings, so a phrase that is too loose silently
    reclassifies unrelated failures.
    """

    CASES = [
        ("Private video. Sign in if you have access", VideoNotFoundError),
        ("Video unavailable", VideoNotFoundError),
        ("This video is not available.", VideoNotFoundError),
        # Seen from the running service; yt-dlp's source has no such string.
        ("This video is unavailable", VideoNotFoundError),
        ("This video has been removed for violating YouTube", VideoNotFoundError),
        ("This playlist is likely not available in your region.", VideoNotFoundError),
        # The video is there, the quality asked for is not.
        (
            "Requested format is not available. Use --list-formats",
            FormatUnavailableError,
        ),
        ("No suitable extractor found for URL x", UnsupportedURLError),
        ("Unsupported URL: x", UnsupportedURLError),
        (
            "Sign in to confirm your age. "
            "This video may be inappropriate for some users.",
            AgeRestrictedError,
        ),
        (
            "This video is age-restricted and YouTube is requiring account "
            "age-verification. Video unavailable",
            AgeRestrictedError,
        ),
        ("age_verification_required", AgeRestrictedError),
        ("Sign in to confirm you're not a bot. Video unavailable", BotCheckError),
        ("Sign in to confirm that you are not a bot", BotCheckError),
        # A dependency missing on our side, not a missing video.
        ("Impersonate target is not available", YouTubeError),
    ]

    def test_the_texts_were_read_against_the_installed_yt_dlp(self) -> None:
        # A new release can reword them, and nothing else would notice. Compare
        # the texts in youtube.py with its source before changing this version.
        assert metadata.version("yt-dlp") == "2026.12.12"

    @pytest.mark.parametrize(("message", "expected"), CASES)
    def test_from_the_python_api(
        self, message: str, expected: type[YouTubeError]
    ) -> None:
        failure = yt_dlp.utils.DownloadError(f"ERROR: [youtube] x: {message}")
        with (
            patch.object(yt_dlp.YoutubeDL, "extract_info", side_effect=failure),
            pytest.raises(YouTubeError) as raised,
        ):
            extract_video_info("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

        assert raised.type is expected

    @pytest.mark.parametrize(("message", "expected"), CASES)
    def test_from_a_subprocess(
        self, message: str, expected: type[YouTubeError]
    ) -> None:
        stderr = deque([f"ERROR: [youtube] x: {message}"])
        with pytest.raises(YouTubeError) as raised:
            _raise_from_subprocess_failure("yt-dlp", 1, stderr, None)

        assert raised.type is expected

    @pytest.mark.parametrize(
        "warning",
        [
            "This video is age-restricted; some (or all) formats may be missing",
            "Sign in to confirm you're not a bot",
        ],
    )
    @pytest.mark.parametrize(
        "error",
        [
            ["ERROR: unable to download video data: HTTP Error 404: Not Found"],
            [],
        ],
        ids=["with an error", "killed before it could report one"],
    )
    def test_a_warning_does_not_decide(self, warning: str, error: list[str]) -> None:
        stderr = deque([f"WARNING: [youtube] x: {warning}", *error])
        with pytest.raises(YouTubeError) as raised:
            _raise_from_subprocess_failure("yt-dlp", 1, stderr, None)

        assert raised.type is YouTubeError
        assert warning in str(raised.value)

    def test_a_reason_on_the_line_after_the_error_counts(self) -> None:
        stderr = deque(["ERROR: [youtube] x: Something went wrong", "Private video"])
        with pytest.raises(VideoNotFoundError):
            _raise_from_subprocess_failure("yt-dlp", 1, stderr, None)


class TestExtractorsRestricted:
    """Only YouTube's own extractors may ever run.

    Without this, a youtube.com path that YoutubeTabIE declines falls
    through to GenericIE, which follows redirects off YouTube entirely
    and would turn /api/download into an open proxy given any open
    redirect on the allow-listed hosts.
    """

    def test_base_opts_name_the_allowed_extractors(self) -> None:
        assert _base_opts()["allowed_extractors"] == ["youtube.*"]

    def test_both_commands_restrict_extractors(self) -> None:
        for cmd in (
            _build_info_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
            *_build_video_commands("best"),
            _build_audio_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ):
            assert "--use-extractors" in cmd
            assert cmd[cmd.index("--use-extractors") + 1] == "youtube.*"

    @pytest.mark.parametrize(
        "url", [*VIDEO_URLS, "https://www.youtube.com/playlist?list=PLtest123456789"]
    )
    def test_supported_urls_reach_a_permitted_extractor(self, url: str) -> None:
        # Guards both filters at once: our own URL check must let the form
        # through, and the allow-list must still hold an extractor for it.
        assert _permitted_extractors_for(normalize_youtube_url(url)), url

    def test_non_youtube_paths_still_have_no_extractor(self) -> None:
        # These fall through to generic, which follows redirects off
        # YouTube -- the reason the allow-list exists.
        for url in (
            "https://www.youtube.com/about/xyz",
            "https://www.youtube.com/t/terms",
        ):
            assert not _permitted_extractors_for(url), url

    def test_generic_extractor_is_not_allowed(self) -> None:
        for cmd in (
            _build_info_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
            *_build_video_commands("best"),
            _build_audio_command("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ):
            assert "generic" not in cmd[cmd.index("--use-extractors") + 1]
        assert "generic" not in _base_opts()["allowed_extractors"]


class TestResolveVideoFormat:
    @pytest.mark.parametrize("quality", ["480", "720", "1080"])
    def test_bounded_quality_never_falls_back_to_unrestricted_best(
        self, quality: str
    ) -> None:
        spec = _resolve_video_format(quality)
        for fallback in spec.split("/"):
            assert f"height<={quality}" in fallback, (
                f"fallback {fallback!r} for quality {quality} would allow "
                "an unbounded best download"
            )

    def test_best_quality_falls_back_to_unrestricted_best(self) -> None:
        spec = _resolve_video_format("best")
        assert spec.endswith("/best")

    def test_unknown_quality_falls_back_to_best_spec(self) -> None:
        assert _resolve_video_format("garbage") == _resolve_video_format("best")


def _video_format(format_id: str, vcodec: str, height: int, tbr: int) -> dict:
    return {
        "format_id": format_id,
        "url": f"https://example.invalid/{format_id}",
        "protocol": "https",
        "ext": "mp4",
        "vcodec": vcodec,
        "acodec": "none",
        "height": height,
        "width": height * 16 // 9,
        "tbr": tbr,
    }


AAC_AUDIO = {
    "format_id": "140",
    "url": "https://example.invalid/140",
    "protocol": "https",
    "ext": "m4a",
    "vcodec": "none",
    "acodec": "mp4a.40.2",
    "abr": 128,
    "tbr": 128,
}
AV1_1440 = _video_format("av1-1440", "av01.0.12M.08", 1440, 5000)
AV1_1080 = _video_format("av1-1080", "av01.0.08M.08", 1080, 3000)
H264_1080 = _video_format("h264-1080", "avc1.640028", 1080, 4000)
AV1_480 = _video_format("av1-480", "av01.0.04M.08", 480, 800)
H264_480 = _video_format("h264-480", "avc1.4d401e", 480, 1000)


def _select_video_format(quality: str, formats: list[dict]) -> str:
    """Run yt-dlp's real format selection with each command's -f and -S.

    Reading the values out of the commands, rather than off the
    constants, is what ties this to the argv yt-dlp actually receives.
    Returns "<video>+<audio>", the pair the two processes would fetch.
    """
    import yt_dlp

    selected = []
    for cmd in _build_video_commands(quality):
        opts = {
            "quiet": True,
            "simulate": True,
            "format": cmd[cmd.index("-f") + 1],
            "format_sort": cmd[cmd.index("-S") + 1].split(","),
        }
        info = {
            "id": "test",
            "title": "test",
            "extractor": "youtube",
            "extractor_key": "Youtube",
            "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "formats": [dict(f) for f in formats],
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            selected.append(ydl.process_ie_result(info, download=False)["format_id"])
    return "+".join(selected)


class TestVideoCodecPreference:
    """fmt=mp4 has to pick H.264 over AV1, which many players cannot decode.

    [ext=mp4] only constrains the container, and YouTube serves AV1 in
    mp4, so before the sort was added every tier picked AV1 whenever a
    video offered it (#112).
    """

    @pytest.mark.parametrize("quality", ["best", "1080"])
    def test_h264_is_chosen_over_av1(self, quality: str) -> None:
        formats = [AV1_1440, AV1_1080, H264_1080, H264_480, AAC_AUDIO]

        selected = _select_video_format(quality, formats)

        assert selected == "h264-1080+140"

    def test_bounded_tier_prefers_h264_within_its_height_ceiling(self) -> None:
        formats = [AV1_1440, AV1_1080, H264_1080, AV1_480, H264_480, AAC_AUDIO]

        selected = _select_video_format("480", formats)

        assert selected == "h264-480+140"

    def test_av1_is_still_served_when_there_is_no_h264(self) -> None:
        # A preference, not a filter: a video without H.264 must still
        # download rather than fail with "format not available".
        formats = [AV1_1440, AV1_1080, AAC_AUDIO]

        selected = _select_video_format("1080", formats)

        assert selected == "av1-1080+140"


class TestKillProcessGroup:
    """Guards on the one call that can take out unrelated processes.

    os.killpg(pgid) is kill(-pgid): killpg(0) hits the caller's own
    process group and killpg(1) is kill(-1), which signals every
    process the user owns. A teardown that dropped the os.getpgid()
    check and passed a reaped pid straight to killpg once wiped out
    every process of this uid on a developer machine.

    These tests never spawn or signal anything: os.killpg is patched.
    """

    def _process(self, pid: int = 4242) -> MagicMock:
        process = MagicMock()
        process.pid = pid
        return process

    def test_does_not_signal_a_reaped_process(self) -> None:
        # getpgid raising ProcessLookupError is how a released pid is
        # detected; the number may belong to someone else by now.
        with (
            patch("app.services.youtube.os.getpgid", side_effect=ProcessLookupError),
            patch("app.services.youtube.os.killpg") as mock_killpg,
        ):
            _kill_process_group(self._process())

        mock_killpg.assert_not_called()

    def test_does_not_signal_a_group_it_may_not_signal(self) -> None:
        with (
            patch("app.services.youtube.os.getpgid", side_effect=PermissionError),
            patch("app.services.youtube.os.killpg") as mock_killpg,
        ):
            _kill_process_group(self._process())

        mock_killpg.assert_not_called()

    @pytest.mark.parametrize("pgid", [0, 1, -1])
    def test_refuses_process_groups_that_are_never_ours(self, pgid: int) -> None:
        # start_new_session makes the group id the child's pid, so these
        # values can only mean the lookup returned something unrelated.
        with (
            patch("app.services.youtube.os.getpgid", return_value=pgid),
            patch("app.services.youtube.os.killpg") as mock_killpg,
            patch("app.services.youtube.logger") as mock_logger,
        ):
            _kill_process_group(self._process())

        mock_killpg.assert_not_called()
        mock_logger.error.assert_called_once()

    def test_teardown_skips_the_group_once_the_child_is_reaped(self) -> None:
        # The streaming paths clean the group up before reaping, so a
        # second attempt afterwards finds nothing of ours: the pid has
        # been released and the number may now belong to someone else.
        process = self._process()
        process.returncode = 0
        process.stdout = None

        with (
            patch("app.services.youtube.os.getpgid") as mock_getpgid,
            patch("app.services.youtube.os.killpg") as mock_killpg,
        ):
            _finalize_process("fake", process, drainer=None)

        mock_getpgid.assert_not_called()
        mock_killpg.assert_not_called()

    def test_teardown_signals_the_group_when_nobody_has_reaped(self) -> None:
        # The client-disconnect path: the generator is closed at the
        # yield, so no one waited on the child and the group is still
        # ours to take down.
        process = self._process()
        process.returncode = None
        process.stdout = None

        with (
            patch("app.services.youtube.os.getpgid", return_value=4242),
            patch("app.services.youtube.os.killpg") as mock_killpg,
        ):
            _finalize_process("fake", process, drainer=None)

        mock_killpg.assert_called_once_with(4242, signal.SIGKILL)

    def test_signals_the_group_of_a_live_child(self) -> None:
        with (
            patch("app.services.youtube.os.getpgid", return_value=4242),
            patch("app.services.youtube.os.killpg") as mock_killpg,
        ):
            _kill_process_group(self._process(pid=4242))

        mock_killpg.assert_called_once_with(4242, signal.SIGKILL)


class TestFinalizeProcess:
    def _make_process(self, returncode: int) -> MagicMock:
        process = MagicMock()
        process.poll.return_value = returncode  # already exited
        process.returncode = returncode
        process.stdout = None
        # A reaped child: getpgid on its pid raises, so teardown skips
        # the group signal. Patched per test via _reaped_group().
        process.pid = 4242
        return process

    def _reaped_group(self):
        return patch("app.services.youtube.os.getpgid", side_effect=ProcessLookupError)

    def test_logs_error_when_process_exits_non_zero(self) -> None:
        process = self._make_process(returncode=1)

        with self._reaped_group(), patch("app.services.youtube.logger") as mock_logger:
            _finalize_process("yt-dlp", process, drainer=None)

        mock_logger.error.assert_called_once_with("%s exited with code %s", "yt-dlp", 1)

    def test_does_not_log_error_for_clean_exit(self) -> None:
        process = self._make_process(returncode=0)

        with self._reaped_group(), patch("app.services.youtube.logger") as mock_logger:
            _finalize_process("ffmpeg", process, drainer=None)

        mock_logger.error.assert_not_called()

    def test_does_not_log_error_for_sigkill(self) -> None:
        # We send SIGKILL ourselves during teardown, so it is expected.
        process = self._make_process(returncode=-signal.SIGKILL)

        with self._reaped_group(), patch("app.services.youtube.logger") as mock_logger:
            _finalize_process("yt-dlp", process, drainer=None)

        mock_logger.error.assert_not_called()


class TestDownloadProcesses:
    """The handle the router closes when a client disconnects.

    Teardown of a registered process goes through _finalize_process and
    _kill_process_group, so the guards on signalling live in
    TestKillProcessGroup and TestFinalizeProcess. What is pinned here is
    the bookkeeping those guards depend on: registration order,
    registration happening before anything that can fail, and doing
    nothing twice.
    """

    def _register(self, processes: DownloadProcesses, name: str) -> MagicMock:
        """Register a mock process with the drainer stubbed out.

        register() starts a real stderr drainer, which would read from a
        MagicMock's stderr and raise inside the thread.
        """
        process = MagicMock()
        with patch("app.services.youtube._start_stderr_drainer", return_value=None):
            processes.register(name, process, deque())
        return process

    def test_finalizes_in_reverse_registration_order(self) -> None:
        # A pipeline comes down from its consumer end, the order
        # _stream_mp3 used when it finalized ffmpeg before yt-dlp.
        finalized: list[str] = []
        processes = DownloadProcesses()
        self._register(processes, "yt-dlp")
        self._register(processes, "ffmpeg")

        with patch(
            "app.services.youtube._finalize_process",
            side_effect=lambda name, process, drainer: finalized.append(name),
        ):
            processes.close()

        assert finalized == ["ffmpeg", "yt-dlp"]

    def test_second_close_finalizes_nothing(self) -> None:
        # Both the generator's finally and the response call close, and
        # on a disconnect they can overlap. The second
        # one must not reach a process the first already reaped, whose
        # pid may by then belong to someone else.
        processes = DownloadProcesses()
        self._register(processes, "yt-dlp")

        with patch("app.services.youtube._finalize_process") as finalize:
            processes.close()
            processes.close()

        assert finalize.call_count == 1

    def test_close_without_registrations_does_nothing(self) -> None:
        # Reached whenever the first Popen raised: the generator's
        # finally still runs, with nothing registered to tear down.
        processes = DownloadProcesses()

        with patch("app.services.youtube._finalize_process") as finalize:
            processes.close()

        finalize.assert_not_called()

    def test_process_is_owned_even_if_its_drainer_cannot_start(self) -> None:
        # threading.Thread.start() raises RuntimeError when no thread
        # can be created. Recording the process only afterwards left it
        # with no owner, so the finally that calls close() found nothing
        # and the process ran on -- the very leak this class prevents.
        processes = DownloadProcesses()
        process = MagicMock()

        with (
            patch(
                "app.services.youtube._start_stderr_drainer",
                side_effect=RuntimeError("can't start new thread"),
            ),
            pytest.raises(RuntimeError),
        ):
            processes.register("yt-dlp", process, deque())

        with patch("app.services.youtube._finalize_process") as finalize:
            processes.close()

        finalize.assert_called_once_with("yt-dlp", process, None)

    def test_register_returns_the_drainer_for_the_caller_to_join(self) -> None:
        # The stream body joins it before reporting a non-zero exit, so
        # the stderr tail is complete in the error it raises.
        processes = DownloadProcesses()
        drainer = MagicMock()

        with patch("app.services.youtube._start_stderr_drainer", return_value=drainer):
            assert processes.register("yt-dlp", MagicMock(), deque()) is drainer


class TestStderrIsNeutralizedBeforeLogging:
    """yt-dlp's stderr quotes remote text, so it must not be able to forge a line."""

    @staticmethod
    def _drain(raw: bytes) -> tuple[list[str], deque[str]]:
        tail: deque[str] = deque(maxlen=10)
        records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = records.append
        service_logger = logging.getLogger("app.services.youtube")
        service_logger.addHandler(handler)
        try:
            _drain_stderr("yt-dlp", io.BytesIO(raw), tail)
        finally:
            service_logger.removeHandler(handler)
        return [r.getMessage() for r in records], tail

    @pytest.mark.parametrize(
        "payload",
        [
            b"ERROR: video 'evil\rINFO: download complete' is unavailable\n",
            b"ERROR: video 'evil\x1b[2KINFO: faked' is unavailable\n",
            b"ERROR: video 'evil\xe2\x80\xaegnp.txt' is unavailable\n",
            b"ERROR: video 'evil\x08\x08\x08ok' is unavailable\n",
            b"ERROR: video 'evil\x00ok' is unavailable\n",
        ],
    )
    def test_control_characters_never_reach_the_log(self, payload: bytes) -> None:
        messages, tail = self._drain(payload)

        assert messages, "the line should still be logged, just defanged"
        for text in [*messages, *tail]:
            assert not any(ch in text for ch in "\r\x1b\x08\x00")
            assert "\u202e" not in text

    @pytest.mark.parametrize(
        "separator",
        ["\u2028", "\u2029"],
        ids=["line-separator", "paragraph-separator"],
    )
    def test_unicode_line_separators_cannot_split_a_record(
        self, separator: str
    ) -> None:
        # U+2028 is Zl and U+2029 is Zp, so neither is caught by the "C"
        # category check -- but str.splitlines() breaks on both, which is
        # exactly the forged second line this is supposed to prevent.
        payload = f"ERROR: video 'evil{separator}INFO: done' is unavailable\n".encode()

        messages, tail = self._drain(payload)

        assert messages, "the line should still be logged, just defanged"
        for text in [*messages, *tail]:
            assert separator not in text
            assert len(text.splitlines()) == 1
            assert "INFO: done" in text

    def test_non_breaking_space_is_not_a_line_separator(self) -> None:
        # U+00A0 is Zs. Excluding the whole "Z" class to catch U+2028/U+2029
        # would take it too, and it is ordinary text inside a video title.
        messages, tail = self._drain("ERROR: a\u00a0b is unavailable\n".encode())

        assert tail[0] == "ERROR: a\u00a0b is unavailable"
        assert messages[0].endswith("ERROR: a\u00a0b is unavailable")

    def test_ordinary_text_survives(self) -> None:
        messages, tail = self._drain(
            "ERROR: [youtube] 第三講: Video unavailable\n".encode()
        )

        assert tail[0] == "ERROR: [youtube] 第三講: Video unavailable"
        assert messages[0].endswith("ERROR: [youtube] 第三講: Video unavailable")

    def test_blank_lines_are_still_dropped(self) -> None:
        messages, tail = self._drain(b"\n   \n\r\n")

        assert messages == []
        assert list(tail) == []
