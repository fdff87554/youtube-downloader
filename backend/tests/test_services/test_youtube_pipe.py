"""Integration tests for subprocess pipe orchestration.

These tests use a small Python program as a stand-in for yt-dlp so the
streaming pipeline can be exercised end-to-end without depending on
external services. They cover the orchestration layer that the
extensive mock-based unit tests in ``test_youtube.py`` cannot reach:
chunk assembly across read boundaries, stderr draining under load, and
binary-missing failure modes.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import http.server
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import types
from collections import deque
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from app.main import create_app
from app.routers.download import CLIENT_CLOSED_REQUEST, _first_chunk_unless_gone
from app.services.youtube import (
    DownloadProcesses,
    UnsupportedURLError,
    VideoNotFoundError,
    YouTubeError,
    _build_audio_command,
    _build_info_command,
    _build_video_commands,
    _extract_info_json,
    _finalize_process,
    _fragmented_mp4_command,
    _stream_through_ffmpeg,
    stream_download,
)

# Linux-only: the project ships as a Linux container and CI runs on
# ubuntu-latest.
PROC_STATUS = "/proc/{pid}/stat"


def _is_alive(pid: int) -> bool:
    """Whether pid exists and is not a zombie awaiting reaping."""
    try:
        with open(PROC_STATUS.format(pid=pid)) as stat:
            state = stat.read().rsplit(") ", 1)[1].split()[0]
    # ESRCH, not ENOENT, is what the kernel returns when the pid is
    # reaped between the lookup and the read. Either way it is gone.
    except FileNotFoundError, ProcessLookupError:
        return False
    return state != "Z"


def _python(source: str) -> list[str]:
    return [sys.executable, "-c", source]


# The ffmpeg stand-ins get their inputs the way ffmpeg does, as pipe:<fd>
# arguments; this reads all of them, in order, into `data`.
READ_INPUTS = (
    "import os, sys\n"
    "data = b''.join(\n"
    "    chunk\n"
    "    for arg in sys.argv[1:]\n"
    "    for chunk in iter(lambda: os.read(int(arg[5:]), 65536), b''))\n"
)


def _stage(source: str):
    """An ffmpeg stand-in: ``source`` runs with the inputs in its argv."""
    return lambda inputs: [*_python(source), *inputs]


# Copies each input to stdout as it arrives, so a stream that never ends
# still reaches the reader.
_passthrough = _stage(
    "import os, sys\n"
    "for arg in sys.argv[1:]:\n"
    "    while chunk := os.read(int(arg[5:]), 65536):\n"
    "        sys.stdout.buffer.write(chunk)\n"
    "        sys.stdout.buffer.flush()\n"
)


def _wait_until_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_alive(pid):
            return True
        time.sleep(0.05)
    return False


class TestStreamOutcomes:
    def test_drains_stderr_without_blocking_stdout(self) -> None:
        # Write enough stderr to overflow the default pipe buffer (~64
        # KiB on Linux) before producing any stdout. Without the stderr
        # drainer thread, the child would block on stderr and never
        # complete the stdout write, so the join would hang.
        cmd = [
            sys.executable,
            "-c",
            "import sys\n"
            "sys.stderr.write('warn\\n' * 20000)\n"
            "sys.stderr.flush()\n"
            "sys.stdout.buffer.write(b'payload')\n",
        ]

        result = b"".join(
            _stream_through_ffmpeg([cmd], _passthrough, processes=DownloadProcesses())
        )

        assert result == b"payload"

    def test_raises_when_process_exits_non_zero_after_empty_stdout(self) -> None:
        # The failure mode that made an unavailable video look like a
        # successful download: no stdout, non-zero exit, generator ends.
        cmd = [sys.executable, "-c", "import sys; sys.exit(1)"]

        with pytest.raises(YouTubeError, match="exited with code 1"):
            list(
                _stream_through_ffmpeg(
                    [cmd], _passthrough, processes=DownloadProcesses()
                )
            )

    def test_raises_when_process_exits_non_zero_after_partial_stdout(self) -> None:
        cmd = [
            sys.executable,
            "-c",
            "import sys\nsys.stdout.buffer.write(b'partial')\nsys.exit(1)\n",
        ]

        with pytest.raises(YouTubeError):
            list(
                _stream_through_ffmpeg(
                    [cmd], _passthrough, processes=DownloadProcesses()
                )
            )

    def test_reports_unavailable_video_as_not_found(self) -> None:
        # yt-dlp writes the reason to stderr and exits non-zero; the
        # caller needs 404 rather than 500 for this case.
        cmd = [
            sys.executable,
            "-c",
            "import sys\n"
            "sys.stderr.write('ERROR: Video unavailable\\n')\n"
            "sys.exit(1)\n",
        ]

        with pytest.raises(VideoNotFoundError, match="Video unavailable"):
            list(
                _stream_through_ffmpeg(
                    [cmd], _passthrough, processes=DownloadProcesses()
                )
            )

    def test_reports_unsupported_url_as_such(self) -> None:
        # What the CLI prints when the extractor allow-list refuses a
        # YouTube path that is not media.
        cmd = [
            sys.executable,
            "-c",
            "import sys\n"
            "sys.stderr.write('ERROR: No suitable extractor found for URL x\\n')\n"
            "sys.exit(1)\n",
        ]

        with pytest.raises(UnsupportedURLError, match="No suitable extractor"):
            list(
                _stream_through_ffmpeg(
                    [cmd], _passthrough, processes=DownloadProcesses()
                )
            )

    def test_clean_exit_with_output_does_not_raise(self) -> None:
        cmd = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'ok')"]

        assert (
            b"".join(
                _stream_through_ffmpeg(
                    [cmd], _passthrough, processes=DownloadProcesses()
                )
            )
            == b"ok"
        )


class TestStreamThroughFfmpeg:
    """The two-stage pipeline shared by the mp3 and mp4 paths."""

    def test_raises_when_a_binary_is_missing(self) -> None:
        with pytest.raises(YouTubeError, match="not installed"):
            list(
                _stream_through_ffmpeg(
                    [["/no/such/binary"]], _passthrough, processes=DownloadProcesses()
                )
            )

    def test_reports_the_ffmpeg_stage_failing(self) -> None:
        producer = _python("import sys; sys.stdout.buffer.write(b'data')")
        failing_stage = _stage(
            READ_INPUTS
            + "sys.stderr.write('Invalid data found when processing input\\n')\n"
            "sys.exit(1)\n"
        )

        with pytest.raises(YouTubeError, match="ffmpeg failed: Invalid data"):
            list(
                _stream_through_ffmpeg(
                    [producer], failing_stage, processes=DownloadProcesses()
                )
            )

    def test_reports_yt_dlp_when_both_stages_fail(self) -> None:
        # ffmpeg failing on a truncated input is only a consequence;
        # the reason worth reporting is on yt-dlp's stderr.
        producer = _python(
            "import sys\nsys.stderr.write('ERROR: Video unavailable\\n')\nsys.exit(1)\n"
        )
        failing_stage = _stage(READ_INPUTS + "sys.exit(1)\n")

        with pytest.raises(VideoNotFoundError, match="Video unavailable"):
            list(
                _stream_through_ffmpeg(
                    [producer], failing_stage, processes=DownloadProcesses()
                )
            )

    def test_every_source_reaches_the_stage_in_order(self) -> None:
        video = _python("import sys; sys.stdout.buffer.write(b'video')")
        audio = _python("import sys; sys.stdout.buffer.write(b'audio')")

        result = b"".join(
            _stream_through_ffmpeg(
                [video, audio], _passthrough, processes=DownloadProcesses()
            )
        )

        assert result == b"videoaudio"

    def test_reports_the_second_source_failing(self) -> None:
        video = _python("import sys; sys.stdout.buffer.write(b'video')")
        audio = _python(
            "import sys\nsys.stderr.write('ERROR: Video unavailable\\n')\nsys.exit(1)\n"
        )

        with pytest.raises(VideoNotFoundError, match="Video unavailable"):
            list(
                _stream_through_ffmpeg(
                    [video, audio], _passthrough, processes=DownloadProcesses()
                )
            )


def _top_level_boxes(data: bytes, count: int) -> list[str]:
    """Names of the first ``count`` ISO BMFF boxes in ``data``."""
    names = []
    offset = 0
    while len(names) < count and offset + 8 <= len(data):
        size = int.from_bytes(data[offset : offset + 4], "big")
        names.append(data[offset + 4 : offset + 8].decode("latin-1"))
        if size < 8:
            break
        offset += size
    return names


# Skipped locally when ffmpeg is missing, but never in CI (GitHub sets
# CI=true): there a missing ffmpeg must fail these tests, not hide them.
needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None and not os.environ.get("CI"),
    reason="needs ffmpeg",
)


# Stands in for the one yt-dlp that resolves the video: prints an info JSON.
INFO_STUB = _python("print('{}')")


def _video_sources(video: list[str], audio: list[str]):
    """Patch the mp4 path's commands: a stub resolution, then two tracks."""
    return _patch_many(
        patch("app.services.youtube._build_info_command", return_value=INFO_STUB),
        patch(
            "app.services.youtube._build_video_commands",
            return_value=(video, audio),
        ),
    )


def _audio_source(audio: list[str]):
    """Patch the mp3 path's commands: a stub resolution, then one track."""
    return _patch_many(
        patch("app.services.youtube._build_info_command", return_value=INFO_STUB),
        patch("app.services.youtube._build_audio_command", return_value=audio),
    )


@contextlib.contextmanager
def _patch_many(*patchers):
    with contextlib.ExitStack() as stack:
        for patcher in patchers:
            stack.enter_context(patcher)
        yield


def _lavfi(source: str, codec: list[str]) -> list[str]:
    """Stands in for one yt-dlp: a two-second single-track stream."""
    return [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        source,
        *codec,
        "-f",
        "matroska",
        "pipe:1",
    ]


LAVFI_VIDEO = _lavfi("testsrc=duration=2:size=320x240:rate=25", ["-c:v", "mpeg4"])
LAVFI_AUDIO = _lavfi("sine=duration=2", ["-c:a", "aac"])


def _stream_types(data: bytes) -> list[str]:
    """Stream types ffmpeg finds in ``data``, e.g. ["video", "audio"].

    Parsed from ffmpeg's own input summary rather than ffprobe, so these
    tests need one binary, not two.
    """
    probe = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", "pipe:0", "-f", "null", "-"],
        input=data,
        capture_output=True,
        check=True,
    )
    # Only the input summary: the null output lists its streams too.
    input_summary = probe.stderr.split(b"Stream mapping:")[0]
    found = re.findall(rb"Stream #0:\d+\S*: (Video|Audio):", input_summary)
    return [kind.decode().lower() for kind in found]


def _audio_seconds(data: bytes) -> float:
    """How long the audio track in ``data`` runs, read by copying it out.

    The last ``time=`` in ffmpeg's progress is where the copied stream
    ended, so a truncated track reports less than its source.
    """
    copy = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", "pipe:0", "-map", "0:a", "-c", "copy"]
        + ["-f", "null", "-"],
        input=data,
        capture_output=True,
        check=True,
    )
    hours, minutes, seconds = re.findall(rb"time=(\d+):(\d+):(\d+\.\d+)", copy.stderr)[
        -1
    ]
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


# LAVFI_AUDIO's length, and how far the merged track may drift from it
# (AAC frames are 1024 samples, about 23 ms at 44.1 kHz).
LAVFI_AUDIO_SECONDS = 2.0
AUDIO_LENGTH_TOLERANCE = 0.1


class TestVideoIsMergedByOurOwnFfmpeg:
    """Video and audio are fetched separately and merged into fragmented MP4.

    A single yt-dlp merging them hands ffmpeg unchunked requests, which
    YouTube throttles and which truncated the audio (#115); it also forces
    MPEG-TS on stdout (#108).
    """

    @pytest.mark.parametrize("quality", ["best", "1080", "720", "480"])
    def test_each_yt_dlp_fetches_a_single_format(self, quality: str) -> None:
        commands = _build_video_commands(quality)

        for cmd in commands:
            assert "+" not in cmd[cmd.index("-f") + 1]
            assert "--merge-output-format" not in cmd

    def test_video_goes_through_the_remux_stage(self) -> None:
        with (
            patch("app.services.youtube._extract_info_json", return_value=b"{}"),
            patch(
                "app.services.youtube._stream_through_ffmpeg", return_value=iter(())
            ) as pipeline,
        ):
            list(stream_download("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "mp4"))

        assert pipeline.call_args.args[1] is _fragmented_mp4_command

    @needs_ffmpeg
    def test_output_is_one_fragmented_mp4_with_both_full_tracks(self) -> None:
        with _video_sources(LAVFI_VIDEO, LAVFI_AUDIO):
            output = b"".join(
                stream_download("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "mp4")
            )

        assert _top_level_boxes(output, 3) == ["ftyp", "moov", "moof"]
        assert _stream_types(output) == ["video", "audio"]
        # Guards our own pipeline cutting the audio short, the symptom of
        # #115. Its cause, YouTube throttling unchunked requests, cannot be
        # reproduced here.
        assert _audio_seconds(output) == pytest.approx(
            LAVFI_AUDIO_SECONDS, abs=AUDIO_LENGTH_TOLERANCE
        )


class TestVideoIsResolvedOnce:
    """One resolution per download, shared by both track downloads.

    Each resolution runs deno for YouTube's player challenge (about 270
    MiB at peak). Resolving per track pushed one 1080p download to 680
    MiB in production, so the tracks read the info JSON instead.
    """

    URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

    def test_only_the_info_command_carries_the_url(self) -> None:
        info = _build_info_command(self.URL)
        tracks = [*_build_video_commands("1080"), _build_audio_command()]

        assert "-J" in info and self.URL in info
        for cmd in tracks:
            assert self.URL not in cmd
            assert cmd[cmd.index("--load-info-json") + 1] == "-"

    @pytest.mark.parametrize(
        ("fmt", "sources", "stage", "tracks"),
        [
            ("mp4", lambda c: _video_sources(c, c), "_fragmented_mp4_command", 2),
            ("mp3", _audio_source, "_mp3_command", 1),
        ],
        ids=["mp4", "mp3"],
    )
    def test_the_info_json_reaches_every_track_download(
        self,
        monkeypatch: pytest.MonkeyPatch,
        fmt: str,
        sources: Callable[[list[str]], contextlib.AbstractContextManager[None]],
        stage: str,
        tracks: int,
    ) -> None:
        echo_stdin = _python(
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
        )
        monkeypatch.setattr(f"app.services.youtube.{stage}", _passthrough)

        with sources(echo_stdin):
            result = b"".join(stream_download(self.URL, fmt))

        assert result == b"{}" * tracks

    def test_a_failed_resolution_raises_before_any_track_starts(self) -> None:
        unavailable = _python(
            "import sys\nsys.stderr.write('ERROR: Video unavailable\\n')\nsys.exit(1)\n"
        )

        with (
            patch("app.services.youtube._build_info_command", return_value=unavailable),
            patch("app.services.youtube._stream_through_ffmpeg") as pipeline,
            pytest.raises(VideoNotFoundError, match="Video unavailable"),
        ):
            next(stream_download(self.URL, "mp4"))

        pipeline.assert_not_called()

    def test_the_resolver_process_group_is_cleaned_up(
        self, tmp_path: pathlib.Path
    ) -> None:
        # deno runs as a child of the resolving yt-dlp; it must not
        # outlive the resolution.
        marker = tmp_path / "grandchild.pid"
        resolver = _python(
            "import subprocess, sys, pathlib\n"
            "child = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            f"pathlib.Path({str(marker)!r}).write_text(str(child.pid))\n"
            "print('{}')\n"
        )

        info = _extract_info_json(resolver, processes=DownloadProcesses())

        grandchild = int(marker.read_text())
        assert info.strip() == b"{}"
        if not _wait_until_dead(grandchild):
            os.kill(grandchild, signal.SIGKILL)
            pytest.fail(f"resolver's child {grandchild} outlived the resolution")


class TestSegmentedSource:
    """The real yt-dlp against an HLS source, which it reads in fragments."""

    FRAGMENTS = {"0.ts": b"a" * 1024, "1.ts": b"b" * 1024, "2.ts": b"c" * 1024}

    def _stream(
        self, site: pathlib.Path, processes: DownloadProcesses
    ) -> Generator[bytes]:
        """Stream the playlist served from ``site``, yt-dlp's output as is."""
        playlist = "".join(f"#EXTINF:2,\n{name}\n" for name in self.FRAGMENTS)
        (site / "v.m3u8").write_text(
            f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n{playlist}#EXT-X-ENDLIST\n"
        )
        handler = functools.partial(
            http.server.SimpleHTTPRequestHandler, directory=str(site)
        )
        command, _audio = _build_video_commands("best")

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            info = {
                "id": "x",
                "title": "t",
                "extractor": "youtube",
                "extractor_key": "Youtube",
                "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "formats": [
                    {
                        "format_id": "hls",
                        "url": f"http://127.0.0.1:{server.server_port}/v.m3u8",
                        "protocol": "m3u8_native",
                        "ext": "mp4",
                        "vcodec": "avc1",
                    }
                ],
            }
            try:
                yield from _stream_through_ffmpeg(
                    # No proxy: one set in the environment would be asked
                    # for the local server.
                    [[sys.executable, "-m", "yt_dlp", "--proxy", "", *command[1:]]],
                    _passthrough,
                    processes=processes,
                    stdin_payload=json.dumps(info).encode(),
                )
            finally:
                server.shutdown()

    def test_a_missing_fragment_fails_the_download(
        self, tmp_path: pathlib.Path
    ) -> None:
        # yt-dlp's default is to skip it and exit 0, leaving a hole.
        for name in ("0.ts", "2.ts"):
            (tmp_path / name).write_bytes(self.FRAGMENTS[name])

        with pytest.raises(YouTubeError, match="fragment 2 not found"):
            list(self._stream(tmp_path, DownloadProcesses()))

    @pytest.mark.parametrize(("fmt", "tracks"), [("mp4", 2), ("mp3", 1)])
    def test_a_format_marked_as_untested_is_tried_out_first(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        fmt: str,
        tracks: int,
    ) -> None:
        # The better format is broken: its playlist is there, its media not.
        (tmp_path / "0.ts").write_bytes(self.FRAGMENTS["0.ts"])
        for name, fragment in (("good", "0.ts"), ("broken", "missing.ts")):
            (tmp_path / f"{name}.m3u8").write_text(
                "#EXTM3U\n#EXT-X-TARGETDURATION:2\n"
                f"#EXTINF:2,\n{fragment}\n#EXT-X-ENDLIST\n"
            )
        handler = functools.partial(
            http.server.SimpleHTTPRequestHandler, directory=str(tmp_path)
        )
        for stage in ("_fragmented_mp4_command", "_mp3_command"):
            monkeypatch.setattr(f"app.services.youtube.{stage}", _passthrough)
        real = [sys.executable, "-m", "yt_dlp", "--proxy", ""]
        video, audio = _build_video_commands("best")
        mp3 = _build_audio_command()

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            formats = [
                {
                    "format_id": name,
                    "url": f"http://127.0.0.1:{server.server_port}/{name}.m3u8",
                    "protocol": "m3u8_native",
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "acodec": "mp4a.40.2",
                    "height": height,
                    "__needs_testing": True,
                }
                for name, height in (("good", 360), ("broken", 720))
            ]
            info = {
                "id": "x",
                "title": "t",
                "extractor": "youtube",
                "extractor_key": "Youtube",
                "formats": formats,
                "requested_formats": formats,
            }
            resolver = _python(f"print({json.dumps(json.dumps(info))})")
            try:
                with (
                    _video_sources([*real, *video[1:]], [*real, *audio[1:]]),
                    _audio_source([*real, *mp3[1:]]),
                    patch(
                        "app.services.youtube._build_info_command",
                        return_value=resolver,
                    ),
                ):
                    result = b"".join(
                        stream_download("https://youtu.be/dQw4w9WgXcQ", fmt)
                    )
            finally:
                server.shutdown()

        assert result == self.FRAGMENTS["0.ts"] * tracks

    def test_it_downloads_from_a_read_only_directory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        # The image runs from one.
        for name, content in self.FRAGMENTS.items():
            (tmp_path / name).write_bytes(content)
        read_only = tmp_path / "app"
        read_only.mkdir(mode=0o555)
        monkeypatch.chdir(read_only)

        result = b"".join(self._stream(tmp_path, DownloadProcesses()))

        assert result == b"".join(self.FRAGMENTS.values())


class TestWorkingDirectories:
    LEAVE_A_FILE = (
        "import os, pathlib, sys, time\n"
        "pathlib.Path('--Frag1').write_bytes(b'media')\n"
        "print(os.getcwd(), flush=True)\n"
    )

    def test_every_track_gets_its_own_and_none_is_left_behind(self) -> None:
        track = _python(self.LEAVE_A_FILE)

        output = b"".join(
            _stream_through_ffmpeg(
                [track, track], _passthrough, processes=DownloadProcesses()
            )
        )

        video, audio = map(pathlib.Path, output.decode().split())
        assert video != audio
        assert not video.exists()
        assert not audio.exists()

    def test_none_is_left_behind_when_the_client_disconnects(self) -> None:
        # Large enough to get past the chunk the stream holds back.
        endless = _python(
            f"{self.LEAVE_A_FILE}while True: print('x' * 65536, flush=True)"
        )
        processes = DownloadProcesses()
        stream = _stream_through_ffmpeg([endless], _passthrough, processes=processes)
        workdir = pathlib.Path(next(stream).split(b"\n")[0].decode())
        assert (workdir / "--Frag1").exists()

        processes.close()

        assert not workdir.exists()

    def test_one_that_could_not_be_deleted_is_tried_again(self) -> None:
        # The client left while a process was still being started, and that
        # process wrote a fragment in the middle of the deletion.
        processes = DownloadProcesses()
        workdir = pathlib.Path(processes.new_workdir())
        with patch("app.services.youtube.shutil.rmtree", side_effect=OSError):
            processes.close()

        processes.close()

        assert not workdir.exists()


def _progressive_mp4(path: pathlib.Path, *, moov_first: bool) -> pathlib.Path:
    """Write a short single-file MP4 with its moov at the front or the end."""
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=2:size=320x240:rate=25",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=2",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            *(["-movflags", "+faststart"] if moov_first else []),
            str(path),
        ],
        check=True,
    )
    return path


def _assert_carries_the_ffmpeg_reason(message: str) -> None:
    """The failure has to say *why*, not just that a stage exited non-zero.

    ``_raise_from_subprocess_failure`` builds its detail as
    ``" | ".join(stderr_tail) or f"exited with code {returncode}"``, so a
    stage run under ``-v quiet`` still raises "ffmpeg failed" -- with the
    fallback string and no cause at all. The absence of that fallback is
    therefore what guards ``-v error``.

    **Deliberately not matching ffmpeg's wording.** The two stages fail
    differently on the same input and the same ffmpeg: the mp3 one at demux
    ("Invalid data found when processing input"), the remux one at header
    write ("dimensions not set", "Could not write header"). Pinning either
    string would not even generalise across the pair, let alone across the
    7.0.2 used here and the 5.1.9 in the image.
    """
    assert "ffmpeg failed" in message
    assert "exited with code" not in message, message
    detail = message.split("ffmpeg failed:", 1)[1].strip()
    assert detail, message


def _cat(path: pathlib.Path) -> list[str]:
    # Stands in for yt-dlp handing over a single progressive format,
    # which it writes to stdout unchanged.
    return [
        sys.executable,
        "-c",
        f"import shutil, sys; shutil.copyfileobj(open({str(path)!r}, 'rb'), "
        "sys.stdout.buffer)",
    ]


@needs_ffmpeg
class TestProgressiveFallbackThroughTheRemux:
    """The single-format fallback reaches the remux stage as a plain MP4.

    ffmpeg can only read that from a pipe when the moov comes first.
    YouTube's progressive itag 18 was observed with moov first; the other
    layout has to fail loudly rather than pass as an empty success.
    """

    def test_moov_first_is_remuxed(self, tmp_path: pathlib.Path) -> None:
        source = _progressive_mp4(tmp_path / "head.mp4", moov_first=True)

        with _video_sources(_cat(source), _cat(source)):
            output = b"".join(
                stream_download("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "mp4")
            )

        assert _top_level_boxes(output, 3) == ["ftyp", "moov", "moof"]

    def test_moov_last_fails_instead_of_serving_an_empty_file(
        self, tmp_path: pathlib.Path
    ) -> None:
        source = _progressive_mp4(tmp_path / "tail.mp4", moov_first=False)

        with _video_sources(_cat(source), _cat(source)):
            stream = stream_download(
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "mp4"
            )

            with pytest.raises(YouTubeError) as excinfo:
                next(stream)

        _assert_carries_the_ffmpeg_reason(str(excinfo.value))


@needs_ffmpeg
class TestProgressiveFallbackThroughTheMp3Stage:
    """``bestaudio/best`` can fall back to a progressive MP4 on this path too.

    #114 fixed the remux stage; this is the same shape one stage over, and
    it reproduces: piping a moov-last progressive MP4 into the previous mp3
    command gave exit 0 and a 143-byte file with no audio. ``-v quiet`` made
    it worse than the mp4 case -- nothing was written to stderr either, so
    the failure left no trace to put in the error detail.
    """

    def test_moov_first_is_converted(self, tmp_path: pathlib.Path) -> None:
        source = _progressive_mp4(tmp_path / "head-audio.mp4", moov_first=True)

        with _audio_source(_cat(source)):
            output = b"".join(
                stream_download("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "mp3")
            )

        # An MPEG audio frame starts with eleven set bits; the previous
        # command's 143-byte output carried an ID3 header and no frame.
        assert len(output) > 10_000
        assert b"\xff\xfb" in output[:4096] or b"\xff\xf3" in output[:4096]

    def test_moov_last_fails_instead_of_serving_an_empty_file(
        self, tmp_path: pathlib.Path
    ) -> None:
        source = _progressive_mp4(tmp_path / "tail-audio.mp4", moov_first=False)

        with _audio_source(_cat(source)):
            stream = stream_download(
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "mp3"
            )

            # next(), not join(): the router commits the 200 with the first
            # chunk, so the failure has to arrive before any byte does.
            with pytest.raises(YouTubeError) as excinfo:
                next(stream)

        _assert_carries_the_ffmpeg_reason(str(excinfo.value))


class TestFailureBeforeTheFirstChunkIsSent:
    """A stage that fails early must fail before anything is yielded.

    The router commits the 200 with the first chunk, so bytes yielded
    ahead of a failure turn an error response into an aborted download.
    """

    def test_failure_after_a_short_output_yields_nothing(self) -> None:
        producer = _python("import sys; sys.stdout.buffer.write(b'header')")
        failing_stage = _stage(
            READ_INPUTS + "sys.stdout.buffer.write(data)\nsys.exit(1)\n"
        )
        stream = _stream_through_ffmpeg(
            [producer], failing_stage, processes=DownloadProcesses()
        )

        with pytest.raises(YouTubeError, match="ffmpeg failed"):
            next(stream)

    def test_output_spanning_several_chunks_still_arrives_whole(self) -> None:
        payload_size = 3 * 65536 + 123
        producer = _python(
            f"import sys; sys.stdout.buffer.write(b'a' * {payload_size})"
        )

        result = b"".join(
            _stream_through_ffmpeg(
                [producer], _passthrough, processes=DownloadProcesses()
            )
        )

        assert result == b"a" * payload_size


@needs_ffmpeg
class TestUnreadableInputOverHttp:
    """What the client sees when the remux cannot read its input (#114)."""

    def test_moov_last_input_is_an_error_response_not_a_video(
        self, client, tmp_path: pathlib.Path
    ) -> None:
        source = _progressive_mp4(tmp_path / "tail.mp4", moov_first=False)

        with _video_sources(_cat(source), _cat(source)):
            response = client.get(
                "/api/download",
                params={
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "fmt": "mp4",
                },
            )

        assert response.status_code == 500
        assert response.headers["content-type"] == "application/json"
        assert response.json()["error"]["code"] == "download_error"

    def test_moov_first_input_is_served_with_samples(
        self, client, tmp_path: pathlib.Path
    ) -> None:
        source = _progressive_mp4(tmp_path / "head.mp4", moov_first=True)

        with _video_sources(_cat(source), _cat(source)):
            response = client.get(
                "/api/download",
                params={
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "fmt": "mp4",
                },
            )

        assert response.status_code == 200
        assert response.headers["content-type"] == "video/mp4"
        assert "mdat" in _top_level_boxes(response.content, 5)


class TestFinalizeProcessKillsGrandchildren:
    """yt-dlp spawns processes of its own, such as deno and ffmpeg.

    Signalling only the direct child left that grandchild holding two
    HTTPS connections, with no socket timeout of its own, for as long
    as the container lived.
    """

    def test_grandchild_does_not_survive_teardown(self) -> None:
        spawner = (
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c',"
            " 'import time; time.sleep(60)'])\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(60)\n"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", spawner],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        assert process.stdout is not None
        grandchild_pid = int(process.stdout.readline())
        assert _is_alive(grandchild_pid)

        _finalize_process("fake", process, drainer=None)

        assert _wait_until_dead(grandchild_pid), (
            f"grandchild {grandchild_pid} outlived teardown"
        )
        assert not _is_alive(process.pid)

    def test_teardown_does_not_signal_the_servers_own_group(self) -> None:
        # start_new_session puts each child in its own group, so the
        # killpg target can never be the process running the tests.
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )

        assert os.getpgid(process.pid) != os.getpgid(0)

        _finalize_process("fake", process, drainer=None)
        assert not _is_alive(process.pid)


class TestGrandchildOutlivingTheParent:
    """The case that matters in production: yt-dlp exits, its child does not.

    yt-dlp starts processes of its own (deno, ffmpeg), so the direct
    child can finish while the grandchild is still running. The stream
    body reaps the child to read its exit status, and a reaped pid can
    be neither found (os.getpgid raises) nor trusted (the number may
    have been reused), so the cleanup has to happen before that.
    """

    def _spawner(self, marker: pathlib.Path, exit_code: int) -> list[str]:
        # The grandchild gets its own stdout: inheriting the pipe would
        # hold it open after the parent exits and the read loop would
        # never see EOF.
        return [
            sys.executable,
            "-c",
            "import subprocess, sys, pathlib\n"
            "child = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            f"pathlib.Path({str(marker)!r}).write_text(str(child.pid))\n"
            "sys.stdout.buffer.write(b'data')\n"
            "sys.stdout.flush()\n"
            f"sys.exit({exit_code})\n",
        ]

    def _grandchild_pid(self, marker: pathlib.Path) -> int:
        return int(marker.read_text())

    def test_grandchild_is_killed_when_the_parent_exits_cleanly(
        self, tmp_path: pathlib.Path
    ) -> None:
        marker = tmp_path / "grandchild.pid"

        assert (
            b"".join(
                _stream_through_ffmpeg(
                    [self._spawner(marker, 0)],
                    _passthrough,
                    processes=DownloadProcesses(),
                )
            )
            == b"data"
        )

        grandchild = self._grandchild_pid(marker)
        if not _wait_until_dead(grandchild):
            os.kill(grandchild, signal.SIGKILL)
            pytest.fail(f"grandchild {grandchild} outlived a clean exit")

    def test_exit_status_survives_the_group_kill(self, tmp_path: pathlib.Path) -> None:
        # The cleanup signals the group while the child is a zombie.
        # Signals to a zombie are discarded, so the failure must still
        # be reported as the child's own non-zero exit, not as SIGKILL.
        marker = tmp_path / "grandchild.pid"

        with pytest.raises(YouTubeError, match="exited with code 1"):
            list(
                _stream_through_ffmpeg(
                    [self._spawner(marker, 1)],
                    _passthrough,
                    processes=DownloadProcesses(),
                )
            )

        grandchild = self._grandchild_pid(marker)
        if not _wait_until_dead(grandchild):
            os.kill(grandchild, signal.SIGKILL)
            pytest.fail(f"grandchild {grandchild} outlived a failed exit")


class TestCloseWhileTheGeneratorIsSuspended:
    """Issue #105: a client disconnect abandons the response iterator.

    Starlette hands a sync iterator to iterate_in_threadpool, which
    never calls close() on it, so cancelling the response leaves the
    generator suspended at its yield and its finally unreached. Across
    31 measured disconnects the finally ran 13 times, all of them
    garbage-collected tens of seconds late, and never at all against a
    real yt-dlp within 90s -- every disconnect left a yt-dlp and an
    ffmpeg downloading to nowhere.

    DownloadProcesses.close is what the response calls instead. These
    tests drive it the same way: from outside a generator that is never
    closed.
    """

    def _forever_with_grandchild(self, marker: pathlib.Path) -> list[str]:
        # Streams until killed, so the generator stays suspended at a
        # yield, and starts a grandchild the way yt-dlp starts deno.
        # The grandchild gets its own stdout so it cannot hold the pipe
        # open and mask a failure to kill it.
        return [
            sys.executable,
            "-c",
            "import os, subprocess, sys, pathlib, time\n"
            "child = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            f"pathlib.Path({str(marker)!r}).write_text(\n"
            "    str(os.getpid()) + ' ' + str(child.pid))\n"
            "while True:\n"
            "    sys.stdout.buffer.write(b'x' * 4096)\n"
            "    sys.stdout.buffer.flush()\n"
            "    time.sleep(0.01)\n",
        ]

    def test_close_kills_the_pipeline_the_generator_never_released(
        self, tmp_path: pathlib.Path
    ) -> None:
        marker = tmp_path / "pids"
        processes = DownloadProcesses()
        stream = _stream_through_ffmpeg(
            [self._forever_with_grandchild(marker)], _passthrough, processes=processes
        )

        assert next(stream)  # the pipeline is live and streaming
        child, grandchild = (int(pid) for pid in marker.read_text().split())
        assert _is_alive(child)
        assert _is_alive(grandchild)

        # The disconnect: the generator is abandoned mid-stream, still
        # suspended at its yield, and close() is all that runs.
        processes.close()

        try:
            assert _wait_until_dead(child), f"yt-dlp stand-in {child} survived"
            assert _wait_until_dead(grandchild), (
                f"ffmpeg stand-in {grandchild} survived"
            )
        finally:
            for pid in (child, grandchild):
                if _is_alive(pid):
                    os.kill(pid, signal.SIGKILL)
            stream.close()

    def test_generator_teardown_after_close_is_a_no_op(
        self, tmp_path: pathlib.Path
    ) -> None:
        # The other half of the race: the response closes first,
        # then the abandoned generator is finally collected and its
        # finally calls close() again. By then the pid has been reaped
        # and may belong to someone else, so nothing may be signalled.
        marker = tmp_path / "pids"
        processes = DownloadProcesses()
        stream = _stream_through_ffmpeg(
            [self._forever_with_grandchild(marker)], _passthrough, processes=processes
        )

        assert next(stream)
        processes.close()

        with patch("app.services.youtube.os.killpg") as killpg:
            stream.close()

        killpg.assert_not_called()


class TestDisconnectWhileYtDlpIsSilent:
    """A client that leaves while nothing is being sent (#141).

    Before the first chunk no response exists yet to clean up, so the
    endpoint has to notice the disconnect itself.
    """

    def _pid(self, tmp_path: pathlib.Path) -> int:
        return int((tmp_path / "pid").read_text())

    def _silent(
        self, tmp_path: pathlib.Path, before: str = ""
    ) -> tuple[list[str], Callable[[], bool], Callable[[], None]]:
        """A process that hangs, whether it has started, and how to kill it."""
        marker = tmp_path / "pid"
        command = _python(
            "import os, pathlib, sys, time\n"
            f"{before}"
            f"pathlib.Path({str(marker)!r}).write_text(str(os.getpid()))\n"
            "time.sleep(20)\n"
        )

        def started() -> bool:
            return marker.exists() and bool(marker.read_text())

        def kill() -> None:
            if started() and _is_alive(pid := self._pid(tmp_path)):
                os.kill(pid, signal.SIGKILL)

        return command, started, kill

    def _statuses_sent(
        self,
        monkeypatch: pytest.MonkeyPatch,
        client_leaves: Callable[[], bool],
        fmt: str = "mp4",
        after_chunks: int = 0,
    ) -> list[int]:
        """Request a download, leave once ``client_leaves`` says so."""
        monkeypatch.setenv("DEBUG", "true")
        app = create_app()
        statuses: list[int] = []
        chunks: list[bytes] = []

        async def receive() -> dict[str, str]:
            while len(chunks) < after_chunks or not client_leaves():
                await asyncio.sleep(0.01)
            return {"type": "http.disconnect"}

        async def send(message) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message["status"])
            elif message["body"]:
                chunks.append(message["body"])

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/download",
            "query_string": f"url=https://youtu.be/dQw4w9WgXcQ&fmt={fmt}".encode(),
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }

        async def drive() -> None:
            await asyncio.wait_for(app(scope, receive, send), timeout=5)

        asyncio.run(drive())
        return statuses

    @pytest.mark.parametrize("silent_stage", ["resolving", "downloading"])
    def test_the_download_is_stopped(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, silent_stage: str
    ) -> None:
        silent, started, kill = self._silent(tmp_path)
        info = silent if silent_stage == "resolving" else INFO_STUB

        try:
            with (
                _audio_source(silent),
                patch("app.services.youtube._build_info_command", return_value=info),
            ):
                self._statuses_sent(monkeypatch, started, "mp3")
            assert _wait_until_dead(self._pid(tmp_path))
        finally:
            kill()

    def test_a_first_chunk_that_comes_too_late_is_not_sent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        closed = threading.Event()

        def late_stream(*_args, **_kwargs):
            assert closed.wait(timeout=5)
            yield b"data"

        original_close = DownloadProcesses.close

        def close(processes: DownloadProcesses) -> None:
            original_close(processes)
            closed.set()

        monkeypatch.setattr(DownloadProcesses, "close", close)
        monkeypatch.setattr("app.routers.download.stream_download", late_stream)

        statuses = self._statuses_sent(monkeypatch, client_leaves=lambda: True)

        assert statuses == [CLIENT_CLOSED_REQUEST]

    def test_a_download_that_stalls_midway_is_stopped(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        # Two chunks are sent and the third is held back, then silence. Left
        # alone, Starlette waits for that read until yt-dlp gives up.
        stalled, started, kill = self._silent(
            tmp_path, before="print('x' * 65536 * 3, flush=True)\n"
        )
        monkeypatch.setattr("app.services.youtube._mp3_command", _passthrough)

        try:
            with _audio_source(stalled):
                statuses = self._statuses_sent(
                    monkeypatch, started, "mp3", after_chunks=2
                )
            assert statuses == [200]
            assert _wait_until_dead(self._pid(tmp_path))
        finally:
            kill()

    def test_a_cancelled_request_stops_the_download(
        self, tmp_path: pathlib.Path
    ) -> None:
        silent, started, kill = self._silent(tmp_path)
        processes = DownloadProcesses()
        stream = _stream_through_ffmpeg([silent], _passthrough, processes=processes)

        async def drive() -> None:
            request = types.SimpleNamespace(receive=asyncio.Event().wait)
            task = asyncio.create_task(
                _first_chunk_unless_gone(request, stream, processes)
            )
            async with asyncio.timeout(5):
                while not started():
                    await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.wait([task], timeout=5)

        try:
            asyncio.run(drive())
            assert _wait_until_dead(self._pid(tmp_path))
        finally:
            kill()

    def test_the_download_is_closed_even_if_no_thread_was_free_for_it(self) -> None:
        # The chunk arrives while close() is still queued for a thread.
        closed: list[bool] = []
        processes = types.SimpleNamespace(close=lambda: closed.append(True))
        left = threading.Event()

        async def receive() -> dict[str, str]:
            left.set()
            return {"type": "http.disconnect"}

        def stream():
            left.wait(timeout=5)
            yield b"data"

        async def drive() -> bytes | None:
            executor = ThreadPoolExecutor(max_workers=1)
            executor.submit(time.sleep, 0.3)
            asyncio.get_running_loop().set_default_executor(executor)
            request = types.SimpleNamespace(receive=receive)
            return await _first_chunk_unless_gone(request, stream(), processes)

        assert asyncio.run(drive()) is None
        assert closed


class TestTeardownFromAnotherThread:
    """close() runs while the generator may be anywhere in its body."""

    def _start(self, source: str) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            _python(source), stderr=subprocess.PIPE, start_new_session=True
        )

    def test_a_process_started_after_close_is_killed(self) -> None:
        # The client left between two processes, with nothing to kill yet.
        processes = DownloadProcesses()
        processes.close()
        process = self._start("import time; time.sleep(10)")

        with pytest.raises(YouTubeError):
            processes.register("yt-dlp", process, deque())

        assert process.returncode == -signal.SIGKILL

    def test_a_pid_is_not_released_while_close_is_signalling_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Holds close() between looking the group up and signalling it, and
        # lets the generator's side try to reap the process meanwhile.
        processes = DownloadProcesses()
        process = self._start("pass")
        processes.register("yt-dlp", process, deque())
        closer = threading.Thread(target=processes.close)
        looked_up, reaped = threading.Event(), threading.Event()
        pid_was_held: list[bool] = []
        real_getpgid = os.getpgid

        def getpgid(pid: int) -> int:
            pgid = real_getpgid(pid)
            if threading.current_thread() is closer:
                looked_up.set()
                reaped.wait(timeout=0.5)
            return pgid

        def killpg(pgid: int, _signal: int) -> None:
            if threading.current_thread() is closer:
                pid_was_held.append(pathlib.Path(f"/proc/{pgid}").exists())

        monkeypatch.setattr(os, "getpgid", getpgid)
        monkeypatch.setattr(os, "killpg", killpg)

        closer.start()
        assert looked_up.wait(timeout=5)
        processes.reap(process)
        reaped.set()
        closer.join(timeout=5)

        assert pid_was_held == [True]


class TestDrainerThatCannotStart:
    """The stderr drainer is started after the process it drains.

    threading.Thread.start() raises RuntimeError when the interpreter
    cannot create a thread, so between Popen and a running drainer there
    is a window where the subprocess exists but nothing owns it. A
    version of this that recorded the process only after the drainer had
    started leaked it: the generator's finally called close(), which
    found nothing registered, and the subprocess ran on.
    """

    def test_process_is_killed_when_the_drainer_cannot_start(self) -> None:
        cmd = [sys.executable, "-c", "import time; time.sleep(60)"]
        started: list[int] = []

        def explode(name: str, process: subprocess.Popen[bytes], tail: object) -> None:
            started.append(process.pid)
            raise RuntimeError("can't start new thread")

        stream = _stream_through_ffmpeg(
            [cmd], _passthrough, processes=DownloadProcesses()
        )

        with (
            patch("app.services.youtube._start_stderr_drainer", explode),
            pytest.raises(RuntimeError),
        ):
            next(stream)

        assert started, "the drainer was never reached"
        pid = started[0]
        try:
            assert _wait_until_dead(pid), f"subprocess {pid} was left running"
        finally:
            if _is_alive(pid):
                os.kill(pid, signal.SIGKILL)

    def _explode_after_recording(self, started: list[int]):
        def explode(name: str, process: subprocess.Popen[bytes], tail: object) -> None:
            started.append(process.pid)
            raise RuntimeError("can't start new thread")

        return explode

    def _assert_killed(self, started: list[int]) -> None:
        assert started, "the drainer was never reached"
        pid = started[0]
        try:
            assert _wait_until_dead(pid), f"subprocess {pid} was left running"
        finally:
            if _is_alive(pid):
                os.kill(pid, signal.SIGKILL)

    def test_resolver_is_killed_when_its_drainer_cannot_start(self) -> None:
        # No response exists yet when the resolution fails, so the
        # router's background close never runs; the resolver has to clean
        # up after itself.
        cmd = [sys.executable, "-c", "import time; time.sleep(60)"]
        started: list[int] = []

        with (
            patch(
                "app.services.youtube._start_stderr_drainer",
                self._explode_after_recording(started),
            ),
            pytest.raises(RuntimeError),
        ):
            _extract_info_json(cmd, processes=DownloadProcesses())

        self._assert_killed(started)

    def test_mp4_download_leaves_no_resolver_behind(self) -> None:
        cmd = [sys.executable, "-c", "import time; time.sleep(60)"]
        started: list[int] = []

        with (
            patch("app.services.youtube._build_info_command", return_value=cmd),
            patch(
                "app.services.youtube._start_stderr_drainer",
                self._explode_after_recording(started),
            ),
            pytest.raises(RuntimeError),
        ):
            next(stream_download("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "mp4"))

        self._assert_killed(started)
