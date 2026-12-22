"""YouTube service layer wrapping yt-dlp for metadata extraction and streaming."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import unicodedata
from collections import deque
from collections.abc import Callable, Generator, Iterable, Sequence
from dataclasses import dataclass
from typing import IO, Any, NoReturn
from urllib.parse import urlsplit, urlunsplit

import yt_dlp
from yt_dlp.extractor.youtube import YoutubeIE

from app.schemas.video import (
    PlaylistEntry,
    PlaylistInfo,
    VideoFormat,
    VideoInfo,
)

logger = logging.getLogger(__name__)

# Scheme and host are case-insensitive per RFC 3986 section 3.1/3.2.2,
# so a pasted "https://WWW.YouTube.com/..." is a valid YouTube URL. The
# trailing "/" is load-bearing: it is what stops youtube.com@evil.com
# and youtube.com.evil.com from matching, so do not relax it.
YOUTUBE_URL_PATTERN = re.compile(
    r"^https?://(?:www\.|m\.)?(?:youtube\.com|youtu\.be)/",
    re.IGNORECASE,
)
_CLIP_PATH_PATTERN = re.compile(r"/clip/([\w-]+)/?", re.ASCII | re.IGNORECASE)

SOCKET_TIMEOUT = 30
CHUNK_SIZE = 65536
STDERR_DRAIN_TIMEOUT = 2.0
# Teardown runs while a response is being torn down, on a worker
# thread either way, so it must not be able to block indefinitely.
PROCESS_EXIT_TIMEOUT = 5.0
MAX_PLAYLIST_SIZE = 200
# How many stderr lines to keep so a failed subprocess can explain itself
# in the error surfaced to the caller. yt-dlp puts the reason on the last
# line or two; the rest is progress noise.
STDERR_TAIL_LINES = 10
# The host allow-list in YOUTUBE_URL_PATTERN validates the string the
# caller sent; it cannot constrain where yt-dlp goes next. Paths that
# YoutubeTabIE declines (about, t/terms, signin, results, ...) fall
# through to GenericIE, which fetches the URL and re-dispatches on the
# final URL after redirects -- youtube.com/about/xyz ends up requesting
# about.youtube. Naming the extractors keeps every request on YouTube.
#
# These are regexes matched against extractor names, not literal names
# (yt_dlp/YoutubeDL.py: "allowed_extractors: List of regexes to match
# against extractor names"). Listing "youtube" and "youtube:tab" matched
# exactly two of the twenty YouTube extractors, so share links such as
# youtu.be/<id>?list=<id> (YoutubeYtBe) and youtube.com/clip/<id>
# (youtube:clip) were rejected outright. "youtube.*" covers all twenty
# and still excludes generic, which is the one that leaves YouTube.
ALLOWED_EXTRACTORS = ("youtube.*",)
# The [ext=mp4] filters in _resolve_video_format constrain the container,
# not the codec, and YouTube serves AV1 in mp4. yt-dlp's default sort
# ranks AV1 first, so without this every tier picked AV1 whenever a video
# had it. Far fewer hardware decoders handle AV1 than H.264: a car head
# unit that plays H.264 MP4 failed on these downloads (#112). This is the
# sort from yt-dlp's own "-t mp4" preset: prefer H.264 and AAC, fall back
# to other codecs only when no H.264 rendition fits the requested height
# ceiling (the [height<=N] filter applies before this sort). YouTube rarely
# offers H.264 above 1080p, so "best" usually tops out there; that trade
# was chosen for compatibility.
VIDEO_FORMAT_SORT = "vcodec:h264,lang,quality,res,fps,hdr:12,acodec:aac"
# The audio half of an mp4 download. Selected by its own yt-dlp process,
# so it cannot share the video's height ceiling -- and does not need one.
# The progressive fallback only matters for videos with no separate audio
# format; ffmpeg then takes just its audio track.
AUDIO_TRACK_FORMAT = "bestaudio[ext=m4a]/best"


def _positive_int_from_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if not raw.isdecimal() or int(raw) == 0:
        raise RuntimeError(f"{name} must be a whole number above 0, not {raw!r}.")
    return int(raw)


# Sized for the 1 GB container in compose.yaml. Idle it uses about 100 MiB,
# resolving a video peaks near 300 because of deno, and a running download
# holds about 130.
MAX_CONCURRENT_DOWNLOADS = _positive_int_from_env("MAX_CONCURRENT_DOWNLOADS", 4)
DOWNLOAD_TIME_LIMIT = 60 * _positive_int_from_env("DOWNLOAD_TIME_LIMIT_MINUTES", 60)
_download_slots = threading.BoundedSemaphore(MAX_CONCURRENT_DOWNLOADS)

# The page gives up on /api/info after 30 seconds and a lookup takes about
# three, so waiting longer than this helps nobody. The queue is bounded as
# well: each one waiting holds a worker thread, and running downloads need
# those to read their next chunk.
LOOKUP_WAIT = 20.0
# Nobody is waiting for a lookup on the page any more by then.
LOOKUP_TURN = 30.0
MAX_QUEUED_LOOKUPS = 10
_lookup_slot = threading.BoundedSemaphore(1)
_lookup_queue = threading.BoundedSemaphore(1 + MAX_QUEUED_LOOKUPS)


class YouTubeError(Exception):
    """Base exception for YouTube service errors."""


class VideoNotFoundError(YouTubeError):
    """Raised when a video cannot be found or is unavailable."""


class InvalidURLError(YouTubeError):
    """Raised when the provided URL is not a valid YouTube URL."""


class FormatUnavailableError(YouTubeError):
    """Raised when the video exists but not in the requested quality.

    Like :class:`UnsupportedURLError`, this describes what the caller
    asked for rather than a server failure, so callers map it to a 4xx.
    """


class UnsupportedURLError(YouTubeError):
    """Raised when the URL is on YouTube but is not media we can fetch.

    Like :class:`PlaylistTooLargeError`, this describes the caller's
    input rather than a server failure, so callers map it to a 4xx.
    """


class AgeRestrictedError(YouTubeError):
    """Raised when YouTube requires an age-verified account for the video.

    The service never signs in, so this is terminal rather than transient:
    no retry and no other quality will help.
    """


class BotCheckError(YouTubeError):
    """Raised when YouTube challenges this deployment as automated traffic.

    Unlike the other failures this says nothing about the video: YouTube
    has flagged the host's IP. It is the signal that the deployment needs a
    PO Token provider or a player client that does not require one, so it
    gets its own code rather than disappearing into a generic 500.
    """


class LiveStreamError(YouTubeError):
    """Raised for a stream that is live, or that YouTube is still processing."""


class ServiceBusyError(YouTubeError):
    """Raised when the service is already doing as much as it has room for."""


class DownloadTimeoutError(YouTubeError):
    """Raised when a download is stopped for running longer than allowed."""


class PlaylistTooLargeError(YouTubeError):
    """Raised when a playlist has more entries than the service serves.

    This is a property of the caller's input, not a server failure, so
    callers map it to a 4xx.
    """


# What each upstream error text means, matched as lowercase substrings. The
# first match wins and the order matters: an age gate, a bot check and a
# missing format are also worded as something "not available".
_FAILURE_MARKERS: tuple[tuple[type[YouTubeError], tuple[str, ...]], ...] = (
    (UnsupportedURLError, ("no suitable extractor", "unsupported url")),
    (FormatUnavailableError, ("requested format is not available",)),
    # From here on the wording is mostly YouTube's own, passed through by
    # yt-dlp, so grepping yt-dlp will not find all of it.
    (
        AgeRestrictedError,
        (
            "age-restricted",
            "confirm your age",
            "age_verification_required",
            "age_check_required",
            "inappropriate for some users",
        ),
    ),
    # Covers both "you're not a bot" and "that you are not a bot".
    (BotCheckError, ("not a bot",)),
    # Anchored on the subject. A bare "not available" also matches
    # "Impersonate target is not available", a dependency missing on our
    # side. Add observed phrasings here rather than loosening the anchor.
    (
        VideoNotFoundError,
        (
            "private video",
            "video unavailable",
            "video is unavailable",
            "video is not available",
            "video has been removed",
            "not available in your region",
        ),
    ),
)


def _classify_failure(detail: str) -> type[YouTubeError]:
    """The service error that matches an upstream error text."""
    lowered = detail.lower()
    for error_type, markers in _FAILURE_MARKERS:
        if any(marker in lowered for marker in markers):
            return error_type
    return YouTubeError


def validate_youtube_url(url: str) -> None:
    """Validate that a URL points to YouTube.

    Callers that go on to hand the URL to yt-dlp should use
    :func:`normalize_youtube_url` instead, which validates and also
    fixes up the casing yt-dlp is picky about.

    Args:
        url: The URL to validate.

    Raises:
        InvalidURLError: If the URL is not a valid YouTube URL.
    """
    if not YOUTUBE_URL_PATTERN.match(url):
        raise InvalidURLError("URL must be a valid YouTube URL.")


def is_playlist_url(url: str) -> bool:
    """Whether a YouTube URL is a /playlist page.

    Decided by path, so watch?v=<id>&list=<id> is the single video the
    user is looking at rather than the list around it.
    """
    return urlsplit(url).path.rstrip("/").lower() == "/playlist"


def normalize_youtube_url(url: str) -> str:
    """Validate a YouTube URL and rewrite it to a form yt-dlp reads as we do.

    Only a single video, a clip or a /playlist gets through. yt-dlp's
    YouTube extractors also accept channels, searches, hashtags and feeds,
    and resolve every video behind one, which let a single request hold a
    worker for hours.

    Every video becomes /watch?v=<id>. With a list parameter left in,
    yt-dlp takes most other forms for the playlist, noplaylist or not:
    /embed/<id>?list=<id> returned the playlist's title and no formats.

    Our pattern accepts any casing of scheme and host, because both are
    case-insensitive per RFC 3986 sections 3.1 and 3.2.2. yt-dlp's
    extractor patterns are not, so those two are lowercased first. IDs are
    case-sensitive and keep their casing.

    Args:
        url: The URL to validate and normalise.

    Returns:
        The normalised URL.

    Raises:
        InvalidURLError: If the URL is not a valid YouTube URL.
        UnsupportedURLError: If it is on YouTube but is neither a single
            video nor a /playlist.
    """
    validate_youtube_url(url)
    parts = urlsplit(url)
    # The pattern guarantees the host is followed immediately by "/",
    # so netloc holds no userinfo or port and is safe to lowercase whole.
    url = urlunsplit(
        parts._replace(scheme=parts.scheme.lower(), netloc=parts.netloc.lower())
    )
    # yt-dlp's own pattern instead of a second set of rules, which would get
    # odd forms wrong: a "#/watch?v=" redirect, for example, outranks the v
    # before it.
    if video_id := YoutubeIE.get_temp_id(url):
        return f"https://www.youtube.com/watch?v={video_id}"
    # On the mobile host yt-dlp does not know clips, only their list parameter.
    if clip := _CLIP_PATH_PATTERN.fullmatch(parts.path):
        return f"https://www.youtube.com/clip/{clip[1]}"
    if is_playlist_url(url):
        return url
    raise UnsupportedURLError("Only single videos and /playlist are supported.")


def extract_video_info(url: str) -> VideoInfo:
    """Extract metadata and available formats for a single video.

    Args:
        url: YouTube video URL.

    Returns:
        VideoInfo with metadata and available formats.

    Raises:
        InvalidURLError: If the URL is not a valid YouTube URL.
        VideoNotFoundError: If the video cannot be found.
        LiveStreamError: If the video is a stream that is live or just ended.
        ServiceBusyError: If too many lookups are waiting already.
        YouTubeError: For other extraction failures.
    """
    url = normalize_youtube_url(url)

    # playlistend backs up the URL check: should yt-dlp still see a list
    # behind a URL we took for one video, it resolves one entry, not all.
    info = _look_up(url, {"noplaylist": True, "playlistend": 1})
    _refuse_live_stream(info)

    formats = _parse_formats(info.get("formats") or [])

    return VideoInfo(
        video_id=info.get("id", ""),
        title=info.get("title", "Unknown"),
        thumbnail=info.get("thumbnail", ""),
        duration=info.get("duration") or 0,
        uploader=info.get("uploader") or info.get("channel", "Unknown"),
        formats=formats,
    )


def _look_up(url: str, options: dict[str, Any]) -> dict[str, Any]:
    """Run yt-dlp's extraction in this process, once it is its turn."""
    with _one_lookup_at_a_time():
        try:
            with yt_dlp.YoutubeDL(_base_opts() | options) as ydl:
                info = ydl.extract_info(url, download=False)
        except yt_dlp.utils.DownloadError as e:
            raise _classify_failure(str(e))(str(e)) from e
        except Exception as e:
            raise YouTubeError(f"Failed to look up the URL: {e}") from e

    if info is None:
        raise VideoNotFoundError("Could not retrieve any information.")
    return info


@contextlib.contextmanager
def _one_lookup_at_a_time() -> Generator[None]:
    """Take a turn at looking something up, waiting for it if need be.

    Playlists take their turn too. Listing one is cheap, but when YouTube
    does not answer with a list, yt-dlp resolves the video behind the URL.

    A turn ends after LOOKUP_TURN even if the lookup does not. Nothing can
    interrupt yt-dlp in this process, so one that hangs would otherwise have
    every link refused until the next restart. It keeps its place in the queue,
    so that the number of lookups still running stays bounded.

    Raises:
        ServiceBusyError: If the queue is full or the wait took too long.
    """
    if not _lookup_queue.acquire(blocking=False):
        raise ServiceBusyError("Too many lookups are waiting.")
    try:
        if not _lookup_slot.acquire(timeout=LOOKUP_WAIT):
            raise ServiceBusyError("No lookup finished in time.")

        ended = threading.Lock()

        def end_turn() -> None:
            if ended.acquire(blocking=False):  # only the first call gets it
                _lookup_slot.release()

        timer = threading.Timer(LOOKUP_TURN, end_turn)
        timer.daemon = True
        try:
            timer.start()
            yield
        finally:
            timer.cancel()
            end_turn()
    finally:
        _lookup_queue.release()


def _refuse_live_stream(info: dict[str, Any]) -> None:
    # Until YouTube has processed a stream that ended (post_live), its info
    # lists every fragment of every format. For six hours that comes to some
    # 47 MB, which each yt-dlp of each download would have to load.
    if info.get("live_status") in ("is_live", "post_live"):
        raise LiveStreamError("The video is a live stream.")


def extract_playlist_info(url: str) -> PlaylistInfo:
    """Extract metadata for a YouTube playlist.

    Args:
        url: YouTube playlist URL.

    Returns:
        PlaylistInfo with playlist metadata and video entries.

    Raises:
        InvalidURLError: If the URL is not a valid YouTube URL.
        VideoNotFoundError: If the playlist cannot be found.
        ServiceBusyError: If too many lookups are waiting already.
        YouTubeError: For other extraction failures.
    """
    url = normalize_youtube_url(url)

    options = {
        "extract_flat": "in_playlist",
        "noplaylist": False,
        # Stop yt-dlp one entry past the limit instead of letting it
        # page through the whole playlist first. Without this the
        # server paid the full extraction cost of a several-thousand
        # video playlist only to reject it, on an endpoint any
        # unauthenticated caller can hit 30 times a minute.
        "playlistend": MAX_PLAYLIST_SIZE + 1,
    }

    info = _look_up(url, options)

    raw_entries = info.get("entries") or []
    if len(raw_entries) > MAX_PLAYLIST_SIZE:
        raise PlaylistTooLargeError(
            f"This playlist has more than {MAX_PLAYLIST_SIZE} videos. "
            "Open a smaller playlist, or download the videos individually."
        )
    entries = [
        PlaylistEntry(
            video_id=e.get("id", ""),
            title=e.get("title", "Unknown"),
            duration=e.get("duration") or 0,
            thumbnail=e.get("thumbnail")
            or (e.get("thumbnails") or [{}])[0].get("url", ""),
        )
        for e in raw_entries
        if e is not None
    ]

    return PlaylistInfo(
        playlist_id=info.get("id", ""),
        title=info.get("title", "Unknown"),
        uploader=info.get("uploader") or info.get("channel", "Unknown"),
        video_count=len(entries),
        entries=entries,
    )


@dataclass
class _SupervisedProcess:
    """A registered subprocess and the thread draining its stderr.

    Mutable because the drainer is attached after registration: see
    ``DownloadProcesses.register``.
    """

    name: str
    process: subprocess.Popen[bytes]
    drainer: threading.Thread | None


class DownloadProcesses:
    """Handle on the subprocesses behind one download stream.

    A stream's subprocesses are started inside the generator that yields
    its chunks, which normally also tears them down in its ``finally``.
    That is not enough on the client-disconnect path: Starlette wraps a
    sync iterator in ``iterate_in_threadpool``, which never calls
    ``close()`` on it, so a cancelled response abandons the generator
    instead of closing it and the ``finally`` runs only if the garbage
    collector happens to reach it -- measured at 13 of 31 disconnects,
    tens of seconds late, and not once within 90s against real yt-dlp.
    Every disconnect therefore left a yt-dlp and an ffmpeg downloading
    to nowhere. Registering them here gives the router something it can
    close itself, and it does so as soon as it hears of the disconnect.

    ``close`` can run while the generator is still working on another
    thread, so every signal to a process and every reaping of one happens
    under the lock. Interleaved, a pid once got released between
    ``os.getpgid`` and ``os.killpg``, which sent SIGKILL to whatever group
    had inherited the number.
    """

    def __init__(self, on_close: Callable[[], None] | None = None) -> None:
        self._entries: list[_SupervisedProcess] = []
        self._workdirs: list[str] = []
        self._lock = threading.Lock()
        self._closed = False
        self._expired = False
        self._timer: threading.Timer | None = None
        self._on_close = on_close

    def expire_after(self, seconds: float) -> None:
        """Stop the download if it has not ended by then."""
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True
        self._timer.start()

    def _expire(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._expired = True
        self.close()

    @property
    def expired(self) -> bool:
        """Whether the download was stopped for taking too long."""
        return self._expired

    def register(
        self,
        name: str,
        process: subprocess.Popen[bytes],
        tail: deque[str],
    ) -> threading.Thread | None:
        """Take ownership of a process and start draining its stderr.

        Starting the drainer is done here, after the process is already
        recorded, because ``Thread.start()`` can raise and a process
        nobody has recorded is a process nobody can kill -- which is
        the leak this class exists to prevent. Leaving that ordering to
        the call sites is what let it regress once already.

        Returns the drainer so the caller can join it before reporting
        a non-zero exit. If ``close`` happens to run in the window
        before the drainer is attached, that thread is not joined; it is
        a daemon that ends at stderr EOF once the process is killed.

        Raises:
            YouTubeError: If the download was closed in the meantime. The
                process has been killed.
        """
        entry = _SupervisedProcess(name, process, None)
        with self._lock:
            if self._closed:
                _finalize_process(name, process, None)
                raise YouTubeError("The download was closed.")
            self._entries.append(entry)
        entry.drainer = _start_stderr_drainer(name, process, tail)
        return entry.drainer

    def new_workdir(self) -> str:
        """Create a working directory for one process, deleted on teardown.

        yt-dlp writes each HLS or DASH fragment to its working directory
        before passing it on. The image's own is read-only, and two
        processes sharing one overwrite each other's fragments, which are
        all named alike. In the container this lands on the /tmp tmpfs.
        """
        with self._lock:
            workdir = tempfile.mkdtemp(prefix="ytdl-")
            self._workdirs.append(workdir)
        return workdir

    def reap(self, process: subprocess.Popen[bytes]) -> int:
        """Wait for a process to end, kill what it left behind, and reap it.

        The group has to go first: anything the process spawned is only
        reachable while its pid is still held.
        """
        _await_exit_without_reaping(process)
        with self._lock:
            if process.returncode is None:
                _kill_process_group(process)
            return process.wait()

    def finalize(self) -> None:
        """Finalize every registered subprocess, newest first.

        Idempotent: entries are dropped as they are finalized, so the
        second caller of a racing pair finds nothing left to do.
        """
        with self._lock:
            self._finalize_entries()

    @property
    def closed(self) -> bool:
        """Whether the download was stopped or has ended."""
        return self._closed

    def close(self) -> None:
        """Finalize like ``finalize``, and let no further process start.

        The first call also runs ``on_close``, once the processes are gone.
        """
        with self._lock:
            first = not self._closed
            self._closed = True
            try:
                self._finalize_entries()
            finally:
                if first:
                    if self._timer:
                        self._timer.cancel()
                    if self._on_close:
                        self._on_close()

    def _finalize_entries(self) -> None:
        pending, self._entries = self._entries, []
        for entry in reversed(pending):
            _finalize_process(entry.name, entry.process, entry.drainer)
        remaining = []
        for workdir in self._workdirs:
            try:
                shutil.rmtree(workdir)
            except OSError:
                # A process still being started can write here meanwhile. It
                # is killed on registering, and the generator closes again.
                logger.exception("Could not delete a download's temporary files")
                remaining.append(workdir)
        self._workdirs = remaining


def begin_download() -> DownloadProcesses:
    """Take a download slot, held until the returned handle is closed.

    Raises:
        ServiceBusyError: If every slot is taken.
    """
    if not _download_slots.acquire(blocking=False):
        raise ServiceBusyError("Every download slot is taken.")
    processes = DownloadProcesses(on_close=_download_slots.release)
    try:
        processes.expire_after(DOWNLOAD_TIME_LIMIT)
    except RuntimeError:  # no thread left for the timer
        processes.close()
        raise
    return processes


def stream_download(
    url: str,
    format_type: str = "mp4",
    quality: str = "best",
    *,
    processes: DownloadProcesses | None = None,
) -> Generator[bytes]:
    """Stream a video download as chunks without storing the file.

    Pipes a yt-dlp subprocess through an ffmpeg stage of our own
    straight to the caller. At most the current fragment of a segmented
    format touches a file, see ``DownloadProcesses.new_workdir``. yt-dlp
    skips post-processors in stdout mode and cannot write MP4 there, so
    ffmpeg converts to MP3 or remuxes to fragmented MP4.

    Args:
        url: YouTube video URL.
        format_type: Output format, either "mp4" or "mp3".
        quality: Quality selection (best, 1080, 720, 480).
        processes: Handle the caller can close to tear the pipeline
            down from outside the generator. Callers serving an HTTP
            response must pass one, because a client disconnect
            abandons this generator without closing it; see
            ``DownloadProcesses``. When omitted, the generator owns a
            private handle and cleans up after itself as before.

    Yields:
        Chunks of the downloaded media.

    Raises:
        InvalidURLError: If the URL is not a valid YouTube URL.
        UnsupportedURLError: If the URL is not a single video.
        YouTubeError: For download failures.
    """
    url = normalize_youtube_url(url)
    if is_playlist_url(url):
        raise UnsupportedURLError("A playlist is downloaded one video at a time.")
    if processes is None:
        processes = DownloadProcesses()

    info_json = _resolve_once(url, processes)
    if format_type == "mp3":
        commands, build_ffmpeg_cmd = [_build_audio_command()], _mp3_command
    else:
        commands = [*_build_video_commands(quality)]
        build_ffmpeg_cmd = _fragmented_mp4_command
    yield from _stream_through_ffmpeg(
        commands, build_ffmpeg_cmd, processes=processes, stdin_payload=info_json
    )


def _resolve_once(url: str, processes: DownloadProcesses) -> bytes:
    """Resolve the video and return the info JSON every track download reads.

    Each resolution runs deno to solve YouTube's player challenge, about 270
    MiB at peak; resolving per track doubled that and pushed one 1080p
    download to 680 MiB in production. With --load-info-json the downloads
    skip extraction entirely.
    """
    with _one_lookup_at_a_time():
        info_json = _extract_info_json(_build_info_command(url), processes=processes)
    info = json.loads(info_json) or {}
    _refuse_live_stream(info)
    # What yt-dlp picked for itself. Left in, a track download would take it
    # over the one format it is asked for; see _build_track_command.
    info.pop("requested_formats", None)
    return json.dumps(info).encode()


def _extract_info_json(cmd: list[str], *, processes: DownloadProcesses) -> bytes:
    """Run a yt-dlp ``-J`` command and return the info JSON it prints.

    The process is registered with ``processes`` like every other, and a
    non-zero exit is classified the same way, so an unavailable video
    still becomes a 404 before any response header is sent.
    """
    tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
    try:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except FileNotFoundError as e:
        raise YouTubeError("yt-dlp is not installed or not in PATH.") from e
    try:
        drainer = processes.register("yt-dlp", process, tail)
        info_json = _stdout_of(process).read()
        if processes.reap(process) != 0:
            _raise_from_subprocess_failure("yt-dlp", process.returncode, tail, drainer)
        return info_json
    finally:
        # Nothing else can reach this process if we fail here: the router
        # only attaches processes.close to a response, and a failure now
        # means no response is ever built. After a clean exit the process
        # is already reaped, so this only drops it from the registry. Not
        # close(): the tracks are still to be downloaded.
        processes.finalize()


def _mp3_command(inputs: Sequence[str]) -> list[str]:
    return [
        "ffmpeg",
        "-nostdin",
        # Same failure the remux stage hit in #114, reproduced on this path:
        # feeding a progressive MP4 whose moov sits after the samples gives
        # exit 0 and a 143-byte file with no audio, which the service then
        # serves as a successful download. bestaudio/best can fetch one, so
        # the fallback reaches here. With -xerror ffmpeg exits non-zero and
        # the stream fails instead.
        "-xerror",
        "-i",
        inputs[0],
        # bestaudio/best can resolve to a progressive stream that still
        # carries video, which the mp3 muxer cannot take.
        "-vn",
        "-f",
        "mp3",
        "-ab",
        "192k",
        # error, not quiet: the stderr tail becomes the failure's detail, and
        # under quiet the above failed with nothing written anywhere at all.
        "-v",
        "error",
        "pipe:1",
    ]


def _fragmented_mp4_command(inputs: Sequence[str]) -> list[str]:
    """ffmpeg merging a video input and an audio input into fragmented MP4.

    A regular MP4 cannot be streamed: its moov index is written after the
    last sample, and moving it to the front means holding the whole file,
    on disk (forbidden here) or in memory (gigabytes). Fragmented MP4 puts
    an empty moov first and indexes each fragment as it goes, so it needs
    neither. default_base_moof is what MSE and CMAF players expect.

    Each track is fetched by its own yt-dlp process and merged here, rather
    than letting one yt-dlp merge them. yt-dlp merges through FFmpegFD, which
    hands ffmpeg each URL for a single unchunked request; YouTube throttles
    those (a 14 MB video took 109 s instead of 3.6 s) and the audio came out
    truncated (#115). Downloaded on their own, both tracks use yt-dlp's
    chunked HTTP downloader. It also sidesteps yt-dlp muxing MP4 to stdout,
    which it forces to MPEG-TS -- not the video/mp4 the response declares, and
    a container in which AV1 loses its codec identification (#108, #112).
    """
    video, audio = inputs
    return [
        "ffmpeg",
        "-nostdin",
        # Without this, input ffmpeg cannot read from a pipe is logged and
        # then ignored: a progressive MP4 with its moov at the end (which the
        # single-format fallback could fetch) came out as a 1.3 KB file with
        # no samples, exit 0, and was served as a successful download. With
        # it the stage exits non-zero and the stream fails instead.
        "-xerror",
        "-i",
        video,
        "-i",
        audio,
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c",
        "copy",
        "-f",
        "mp4",
        "-movflags",
        "+frag_keyframe+empty_moov+default_base_moof",
        "-v",
        "error",
        "pipe:1",
    ]


def _stream_through_ffmpeg(
    ytdlp_cmds: Sequence[list[str]],
    build_ffmpeg_cmd: Callable[[Sequence[str]], list[str]],
    *,
    processes: DownloadProcesses,
    stdin_payload: bytes | None = None,
) -> Generator[bytes]:
    """Stream the output of yt-dlp processes through an ffmpeg stage.

    Each yt-dlp writes to its own pipe, and ``build_ffmpeg_cmd`` gets one
    ffmpeg input per command, in order (``pipe:<fd>``); the command it
    returns must write ``pipe:1``. Every process is registered with
    ``processes`` so a disconnect can tear the pipeline down from outside
    the generator. ``stdin_payload``, when given, is written to each
    yt-dlp's stdin (the info JSON for ``--load-info-json -``).
    """
    sources: list[
        tuple[subprocess.Popen[bytes], deque[str], threading.Thread | None]
    ] = []
    ffmpeg_tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
    try:
        try:
            for ytdlp_cmd in ytdlp_cmds:
                ytdlp_proc = subprocess.Popen(
                    ytdlp_cmd,
                    stdin=subprocess.DEVNULL
                    if stdin_payload is None
                    else subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=processes.new_workdir(),
                    start_new_session=True,
                )
                tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
                # Registered before ffmpeg starts: if ffmpeg turns out to
                # be missing, this is the only handle that can still reach
                # yt-dlp.
                drainer = processes.register("yt-dlp", ytdlp_proc, tail)
                sources.append((ytdlp_proc, tail, drainer))
                if stdin_payload is not None:
                    _feed_stdin(ytdlp_proc, stdin_payload)

            input_fds = [_stdout_of(proc).fileno() for proc, _, _ in sources]
            ffmpeg_proc = subprocess.Popen(
                build_ffmpeg_cmd([f"pipe:{fd}" for fd in input_fds]),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=input_fds,
                start_new_session=True,
            )
            ffmpeg_drainer = processes.register("ffmpeg", ffmpeg_proc, ffmpeg_tail)
        except FileNotFoundError as e:
            raise YouTubeError(
                "yt-dlp or ffmpeg is not installed or not in PATH."
            ) from e

        # Close our handles on the yt-dlp pipes so ffmpeg owns them; a
        # yt-dlp receives SIGPIPE if ffmpeg exits early.
        for proc, _, _ in sources:
            if proc.stdout:
                proc.stdout.close()

        if ffmpeg_proc.stdout is None:
            raise YouTubeError("Failed to open ffmpeg stdout pipe.")
        # One chunk is held back until the exit statuses are known. The
        # router sends the 200 as soon as the first chunk arrives, so a
        # stage that fails after writing only a header -- ffmpeg emits
        # about 1.3 KB of ftyp/moov before it discovers an unreadable
        # input -- used to reach the client as an aborted video/mp4.
        # Held back, a failure within the first chunk surfaces before the
        # headers and becomes an error response instead.
        held = b""
        while True:
            chunk = ffmpeg_proc.stdout.read(CHUNK_SIZE)
            if not chunk:
                break
            if held:
                yield held
            held = chunk

        # A non-zero exit below means the download failed; without the
        # checks the generator would end normally and the caller would
        # serve a successful-looking but truncated response.
        for proc in (*(proc for proc, _, _ in sources), ffmpeg_proc):
            processes.reap(proc)

        # yt-dlp is checked first: when it fails, ffmpeg's own non-zero
        # exit is only a consequence of receiving a truncated stream,
        # and yt-dlp's stderr carries the reason worth reporting.
        for proc, tail, drainer in sources:
            if proc.returncode != 0:
                _raise_from_subprocess_failure("yt-dlp", proc.returncode, tail, drainer)
        if ffmpeg_proc.returncode != 0:
            _raise_from_subprocess_failure(
                "ffmpeg", ffmpeg_proc.returncode, ffmpeg_tail, ffmpeg_drainer
            )
        if held:
            yield held
    except Exception as e:
        # closed goes first: it is set last, so a time limit that runs out
        # between the two checks cannot swallow a failure of the pipeline.
        if not processes.closed:
            raise
        # Ending normally would pass off what was sent so far as the whole
        # file. A client that left is the one case where nobody is misled.
        if processes.expired:
            raise DownloadTimeoutError("The download ran out of time.") from e
    finally:
        # Reverse registration order, so the pipeline comes down from
        # its consumer end -- the order this block used before teardown
        # moved behind a single locked entry point.
        processes.close()


def _stdout_of(process: subprocess.Popen[bytes]) -> IO[bytes]:
    if process.stdout is None:
        raise YouTubeError("Failed to open yt-dlp stdout pipe.")
    return process.stdout


def _feed_stdin(process: subprocess.Popen[bytes], payload: bytes) -> None:
    """Write ``payload`` to the process's stdin and close it.

    Written in full before anything is read from stdout: yt-dlp's
    --load-info-json reads all of its input before it writes a byte, so
    the pipe drains as it fills. A process that dies first raises
    BrokenPipeError, which is left to its exit status to report.
    """
    if process.stdin is None:
        return
    with contextlib.suppress(BrokenPipeError):
        process.stdin.write(payload)
    with contextlib.suppress(BrokenPipeError):
        process.stdin.close()


# The two separators Python treats as line breaks that are not in the "C"
# category: U+2028 LINE SEPARATOR is Zl and U+2029 PARAGRAPH SEPARATOR is Zp.
# str.splitlines() breaks on both, so a log consumer that splits lines sees a
# forged line even though neither is a control character. Named explicitly
# rather than excluding all of "Z": that class also holds U+00A0 NO-BREAK
# SPACE and the other spaces, which are ordinary text in a title and must
# survive.
_LINE_SEPARATORS = ("\u2028", "\u2029")


def _neutralize_control_chars(text: str) -> str:
    """Replace control, format and line-separator characters with spaces.

    yt-dlp's stderr carries remote-controlled text: the error line for a
    video quotes its title, and yt-dlp colours its own output. Only the
    trailing newline is stripped by the reader, so a title holding a bare
    carriage return, an ANSI erase-line sequence or U+202E arrives intact
    and can overwrite or reorder what an operator reads in the log. Every
    Unicode "C" category character goes, which covers C0/C1 controls and
    format characters such as the bidi overrides, plus the two separators
    in ``_LINE_SEPARATORS`` that sit outside that class but still break a
    line for anything calling ``str.splitlines()``.
    """
    return "".join(
        " "
        if unicodedata.category(ch).startswith("C") or ch in _LINE_SEPARATORS
        else ch
        for ch in text
    )


class _YtDlpLogger:
    """Routes yt-dlp's Python-API output into this module's logger.

    The subprocess path gets this for free: its warnings reach stderr and
    ``_drain_stderr`` forwards them. ``/api/info`` and the playlist path use
    ``yt_dlp.YoutubeDL`` instead, which writes to stderr itself unless given
    a logger -- so dropping ``no_warnings`` there without this would send
    warnings around the structured logger rather than through it (#111).

    yt-dlp calls ``debug`` for both debug and info output, marking the
    former with a leading ``[debug] ``. Text is neutralised for the same
    reason as on the stderr path: it quotes remote-controlled titles.
    """

    def __init__(self, target: logging.Logger) -> None:
        self._log = target

    def debug(self, msg: str) -> None:
        if msg.startswith("[debug] "):
            self._log.debug("yt-dlp: %s", _neutralize_control_chars(msg))
        else:
            self._log.info("yt-dlp: %s", _neutralize_control_chars(msg))

    def info(self, msg: str) -> None:
        self._log.info("yt-dlp: %s", _neutralize_control_chars(msg))

    def warning(self, msg: str) -> None:
        self._log.warning("yt-dlp: %s", _neutralize_control_chars(msg))

    def error(self, msg: str) -> None:
        self._log.error("yt-dlp: %s", _neutralize_control_chars(msg))


def _drain_stderr(name: str, stream: IO[bytes], tail: deque[str]) -> None:
    """Forward subprocess stderr lines to the logger, keeping the tail.

    ``tail`` is a bounded deque owned by the caller; it lets a failed
    subprocess explain itself in the error raised to the caller without
    holding the whole stderr stream in memory.
    """
    try:
        for line in iter(stream.readline, b""):
            text = _neutralize_control_chars(
                line.decode("utf-8", errors="replace")
            ).strip()
            if text:
                logger.warning("%s: %s", name, text)
                tail.append(text)
    finally:
        with contextlib.suppress(Exception):
            stream.close()


def _start_stderr_drainer(
    name: str, process: subprocess.Popen[bytes], tail: deque[str]
) -> threading.Thread | None:
    """Spawn a daemon thread that drains process.stderr into the logger."""
    if process.stderr is None:
        return None
    drainer = threading.Thread(
        target=_drain_stderr,
        args=(name, process.stderr, tail),
        daemon=True,
    )
    drainer.start()
    return drainer


def _raise_from_subprocess_failure(
    name: str,
    returncode: int,
    stderr_tail: deque[str],
    drainer: threading.Thread | None,
) -> NoReturn:
    """Turn a non-zero subprocess exit into the matching service error.

    Waits briefly for the stderr drainer so the tail is complete.
    """
    if drainer is not None:
        drainer.join(timeout=STDERR_DRAIN_TIMEOUT)
    detail = " | ".join(stderr_tail) or f"exited with code {returncode}"
    raise _classify_failure(_reported_error(stderr_tail))(f"{name} failed: {detail}")


def _reported_error(stderr_tail: Iterable[str]) -> str:
    """What a process wrote to stderr, without the warnings.

    yt-dlp also warns about an age gate or a bot check it then gets past, so
    a warning says nothing about why the download failed.
    """
    return "\n".join(line for line in stderr_tail if not line.startswith("WARNING:"))


def _await_exit_without_reaping(process: subprocess.Popen[bytes]) -> None:
    """Block until the subprocess exits, leaving it unreaped.

    WNOWAIT keeps the child in its zombie state, which keeps its pid
    allocated. That is what makes the group cleanup that follows safe
    *and* effective: while the pid is held it cannot have been reused,
    so os.getpgid still identifies our group, and anything the child
    spawned is still in it. Reaping first -- as Popen.wait does --
    releases the pid, and then teardown can neither find the group nor
    trust the number it was given.

    Signals sent to a zombie are discarded, so the exit status the
    caller reads afterwards is the one the child actually produced.
    """
    with contextlib.suppress(ChildProcessError):
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)


def _finalize_process(
    name: str, process: subprocess.Popen[bytes], drainer: threading.Thread | None
) -> None:
    """Terminate, wait, join the stderr drainer, and log non-zero exits."""
    # returncode, not poll(): reading the attribute tells us whether
    # Popen has already reaped the child, while poll() would do the
    # reaping itself and release the pid we are about to look up.
    #
    # Once reaped there is nothing left to signal -- the callers that
    # reap do the group cleanup first, while the pid is still held --
    # and the number may already belong to someone else, so signalling
    # it could reach an unrelated process group. Still None means
    # nobody has waited on this child, which is the disconnect path,
    # and there the group does need taking down.
    if process.returncode is None:
        _kill_process_group(process)
    if process.stdout:
        with contextlib.suppress(Exception):
            process.stdout.close()
    try:
        process.wait(timeout=PROCESS_EXIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        logger.error("%s did not exit within %ss", name, PROCESS_EXIT_TIMEOUT)
        return
    if drainer is not None:
        drainer.join(timeout=STDERR_DRAIN_TIMEOUT)
    # Treat SIGKILL as a clean teardown we initiated; everything else is
    # an unexpected failure that operators need to see in the logs.
    if process.returncode not in (0, -signal.SIGKILL):
        logger.error("%s exited with code %s", name, process.returncode)


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    """SIGKILL the subprocess along with anything it spawned.

    yt-dlp starts processes of its own -- deno to solve YouTube's player
    challenges, ffmpeg whenever it merges formats or fetches a segmented
    one -- so killing only the direct child can leave a grandchild behind,
    ffmpeg holding HTTPS connections with no socket timeout of its own.
    Every subprocess here is started with ``start_new_session=True``, so
    its process group id equals its pid.

    Two things here are load-bearing. Do not remove either.

    ``os.getpgid`` is not a lookup for convenience: it is the proof
    that the pid is still ours to signal. It succeeds while the child
    runs and while it is a zombie -- in both states the pid is still
    held and cannot have been reused -- and raises ProcessLookupError
    once the child has been reaped. Passing ``process.pid`` straight to
    killpg instead skips that check and can signal whatever process
    group has since inherited the number.

    The ``pgid <= 1`` refusal is the backstop, because killpg is
    kill(-pgid): killpg(0) signals *our own* process group, and
    killpg(1) is kill(-1), which signals every process this user owns.
    A group we created can never be 0 or 1.
    """
    try:
        pgid = os.getpgid(process.pid)
    except ProcessLookupError, PermissionError:
        # Already reaped, or not ours: there is nothing safe to signal.
        return
    if pgid <= 1:
        logger.error("refusing to signal process group %s", pgid)
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


def build_download_filename(
    title: str | None,
    format_type: str = "mp4",
) -> str:
    """Build a download filename from a video title.

    Args:
        title: Video title (already known by caller). Falls back to
            "download" if None or empty.
        format_type: Output format (mp4 or mp3).

    Returns:
        Sanitized filename with appropriate extension.
    """
    name = _sanitize_filename(title) if title else "download"
    ext = "mp3" if format_type == "mp3" else "mp4"
    return f"{name}.{ext}"


# Both subprocess commands below pass --ignore-config. A yt-dlp.conf found
# anywhere on yt-dlp's search path -- next to the binary, ~/.config/yt-dlp,
# ~/.yt-dlp, /etc/yt-dlp -- is merged into argv by its CLI entry point, and
# could re-enable --exec, an external downloader, a cookie file, or -P/-o.
# The last of those would put media on disk and break the no-disk-I/O
# guarantee this service is built around. The /api/info path is unaffected:
# it drives yt-dlp through the Python API, which never reads those files.
def _build_audio_command() -> list[str]:
    return _build_track_command("bestaudio/best")


def _build_info_command(url: str) -> list[str]:
    """yt-dlp command that resolves a video once and prints its info JSON."""
    return [*_YTDLP_BASE_ARGS, "-J", url]


def _build_video_commands(quality: str) -> tuple[list[str], list[str]]:
    """yt-dlp commands for the video and the audio track, in that order.

    Each selects a single format, so neither yt-dlp merges anything.
    """
    sort = ["-S", VIDEO_FORMAT_SORT]
    return (
        _build_track_command(_resolve_video_format(quality), sort),
        _build_track_command(AUDIO_TRACK_FORMAT, sort),
    )


# --use-extractors still matters with --load-info-json: when a stored
# format fails to download, yt-dlp re-extracts from the info's
# webpage_url, and that must stay on YouTube's extractors too.
_YTDLP_BASE_ARGS = (
    "yt-dlp",
    "--ignore-config",
    "--use-extractors",
    ",".join(ALLOWED_EXTRACTORS),
    "--no-playlist",
    # Backs up normalize_youtube_url, like playlistend in extract_video_info.
    "--playlist-items",
    "1",
    # --quiet without --no-warnings: progress and the file listing stay off
    # stderr (they would drown the drainer), but warnings get through. Before
    # #110 every extraction in the container reported "Signature solving
    # failed" and "n challenge solving failed" and none of it reached
    # `docker compose logs`, so the service could say it was degraded and
    # nobody could hear it (#111). _drain_stderr already routes these to the
    # logger.
    "--quiet",
    "--no-cache-dir",
    "--socket-timeout",
    str(SOCKET_TIMEOUT),
    # By default yt-dlp skips a fragment it cannot fetch and exits 0, which
    # we would serve as a complete file with a hole in it.
    "--abort-on-unavailable-fragments",
)


def _build_track_command(format_spec: str, extra: Sequence[str] = ()) -> list[str]:
    """yt-dlp command streaming one format to stdout.

    It reads the info JSON from stdin instead of resolving the video again;
    see _resolve_once. By default yt-dlp drops its internal fields from that
    JSON, among them the mark on formats it has to try out first: the HLS
    ones of a video uploaded in the last two days are often broken.
    """
    from_info = ["--no-clean-info-json", "--load-info-json", "-"]
    return [*_YTDLP_BASE_ARGS, "-f", format_spec, *extra, "-o", "-", *from_info]


def _resolve_video_format(quality: str) -> str:
    """Build the yt-dlp format spec for the video track of a quality.

    Each height-bounded entry keeps the height ceiling on every fallback
    so that requesting 480p never silently downloads 1080p when the
    requested resolution is unavailable. The "best" tier has no ceiling
    so it falls all the way back to whatever yt-dlp can produce. The
    progressive fallbacks carry audio too; ffmpeg only takes their video.
    """
    best_video = "bestvideo[ext=mp4]"
    quality_map = {
        "best": f"{best_video}/best[ext=mp4]/best",
        "1080": f"{best_video}[height<=1080]/best[height<=1080]",
        "720": f"{best_video}[height<=720]/best[height<=720]",
        "480": f"{best_video}[height<=480]/best[height<=480]",
    }
    return quality_map.get(quality, quality_map["best"])


def _base_opts() -> dict[str, Any]:
    return {
        # quiet but not no_warnings, and a logger so the warnings land in the
        # structured log instead of on stderr -- see _YtDlpLogger and #111.
        "quiet": True,
        "logger": _YtDlpLogger(logger),
        "socket_timeout": SOCKET_TIMEOUT,
        "allowed_extractors": list(ALLOWED_EXTRACTORS),
        # Disable yt-dlp's player JS cache so the service writes nothing
        # to ~/.cache/yt-dlp at runtime.
        "cachedir": False,
    }


def _parse_formats(raw_formats: list[dict[str, Any]]) -> list[VideoFormat]:
    seen_qualities: set[str] = set()
    formats: list[VideoFormat] = []

    for f in raw_formats:
        height = f.get("height")
        has_video = f.get("vcodec", "none") != "none"
        has_audio = f.get("acodec", "none") != "none"

        if has_video and height:
            quality = f"{height}p"
        elif has_audio and not has_video:
            quality = "audio"
        else:
            continue

        key = f"{quality}-{f.get('ext', '')}"
        if key in seen_qualities:
            continue
        seen_qualities.add(key)

        filesize = f.get("filesize") or f.get("filesize_approx")

        formats.append(
            VideoFormat(
                format_id=f.get("format_id", ""),
                ext=f.get("ext", ""),
                quality=quality,
                has_video=has_video,
                has_audio=has_audio,
                filesize_approx=filesize,
            )
        )

    return formats


def _sanitize_filename(name: str) -> str:
    sanitized = re.sub(r'[<>:"/\\|?*]', "_", name)
    sanitized = sanitized.strip(". ")
    return sanitized[:200] if sanitized else "download"
