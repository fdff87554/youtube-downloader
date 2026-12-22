"""API endpoint for streaming video/audio downloads."""

import asyncio
from collections.abc import Generator, Iterable
from enum import StrEnum
from itertools import chain
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.types import Message, Receive, Scope, Send

from app.limiter import limiter
from app.routers.shared import (
    AGE_RESTRICTED_MESSAGE,
    BOT_CHECK_MESSAGE,
    FORMAT_UNAVAILABLE_MESSAGE,
    UNSUPPORTED_URL_MESSAGE,
    error_response,
)
from app.schemas.video import ErrorEnvelope
from app.services.youtube import (
    AgeRestrictedError,
    BotCheckError,
    DownloadProcesses,
    FormatUnavailableError,
    InvalidURLError,
    UnsupportedURLError,
    VideoNotFoundError,
    YouTubeError,
    build_download_filename,
    normalize_youtube_url,
    stream_download,
)

router = APIRouter(prefix="/api", tags=["download"])


class FormatType(StrEnum):
    """Supported download format types."""

    MP4 = "mp4"
    MP3 = "mp3"


class Quality(StrEnum):
    """Supported video quality levels."""

    BEST = "best"
    Q1080 = "1080"
    Q720 = "720"
    Q480 = "480"


MEDIA_TYPES = {
    FormatType.MP4: "video/mp4",
    FormatType.MP3: "audio/mpeg",
}

# nginx's status for a client that closed the connection. Nobody receives it.
CLIENT_CLOSED_REQUEST = 499


@router.get(
    "/download",
    response_model=None,
    responses={
        200: {"content": {"video/mp4": {}, "audio/mpeg": {}}},
        400: {"model": ErrorEnvelope},
        403: {"model": ErrorEnvelope},
        404: {"model": ErrorEnvelope},
        500: {"model": ErrorEnvelope},
        503: {"model": ErrorEnvelope},
    },
)
@limiter.limit("5/minute")
async def download_video(
    request: Request,
    url: str = Query(..., description="YouTube video URL"),
    fmt: FormatType = FormatType.MP4,
    quality: Quality = Quality.BEST,
    title: str | None = Query(None, description="Video title for filename"),
) -> Response:
    """Stream a YouTube video or audio download.

    Pipes yt-dlp output directly to the HTTP response with zero disk I/O.

    Args:
        url: YouTube video URL.
        fmt: Output format (mp4 or mp3).
        quality: Video quality (best, 1080, 720, 480).
        title: Optional video title for the download filename.

    Returns:
        StreamingResponse with the media content.
    """
    try:
        url = normalize_youtube_url(url)
        filename = build_download_filename(title, fmt.value)
        media_type = MEDIA_TYPES[fmt]
        encoded_filename = quote(filename)

        processes = DownloadProcesses()
        stream = stream_download(url, fmt.value, quality.value, processes=processes)
        first_chunk = await _first_chunk_unless_gone(request, stream, processes)
        if first_chunk is None:
            return Response(status_code=CLIENT_CLOSED_REQUEST)

        return _DownloadResponse(
            chain((first_chunk,), stream),
            processes,
            media_type=media_type,
            headers={
                "Content-Disposition": (
                    f"attachment; "
                    f'filename="{encoded_filename}"; '
                    f"filename*=UTF-8''{encoded_filename}"
                ),
            },
        )
    except InvalidURLError as e:
        return error_response(400, "invalid_url", str(e))
    except FormatUnavailableError as e:
        return error_response(
            400,
            "format_unavailable",
            FORMAT_UNAVAILABLE_MESSAGE,
            detail=str(e),
        )
    except UnsupportedURLError as e:
        return error_response(
            400,
            "unsupported_url",
            UNSUPPORTED_URL_MESSAGE,
            detail=str(e),
        )
    except AgeRestrictedError as e:
        return error_response(
            403,
            "age_restricted",
            AGE_RESTRICTED_MESSAGE,
            detail=str(e),
        )
    except BotCheckError as e:
        # 503, not 500: the request was well-formed and the video is fine.
        # YouTube is throttling this host, so a later attempt may work.
        return error_response(
            503,
            "bot_check",
            BOT_CHECK_MESSAGE,
            detail=str(e),
        )
    except VideoNotFoundError as e:
        return error_response(
            404,
            "not_found",
            "The requested video is not available.",
            detail=str(e),
        )
    except YouTubeError as e:
        return error_response(
            500,
            "download_error",
            "Could not start the download. Please try again.",
            detail=str(e),
        )


class _DownloadResponse(StreamingResponse):
    """Streams a download and stops it when the response ends or the client leaves.

    Starlette abandons the iterator of a cancelled response instead of
    closing it, so the generator's own finally cannot be relied on to kill
    yt-dlp and ffmpeg. Starlette also waits for the read in progress first,
    and with a stalled source that read only ends once the processes are
    killed. So they are killed on the disconnect itself.
    """

    def __init__(
        self, content: Iterable[bytes], processes: DownloadProcesses, **options: Any
    ) -> None:
        super().__init__(content, **options)
        self._processes = processes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def receive_and_close() -> Message:
            message = await receive()
            if message["type"] == "http.disconnect":
                await asyncio.to_thread(self._processes.close)
            return message

        try:
            await super().__call__(scope, receive_and_close, send)
        finally:
            await asyncio.to_thread(self._processes.close)


async def _first_chunk_unless_gone(
    request: Request, stream: Generator[bytes], processes: DownloadProcesses
) -> bytes | None:
    """Wait for the first chunk, or return None once the client has left.

    The wait can last minutes and runs in a worker thread, off the event
    loop. No response exists yet to stop the download, so an early
    disconnect has to be noticed here or yt-dlp keeps running for nobody.
    Unless a chunk is returned, the download has been closed.
    """
    client_left = asyncio.Event()

    async def close_on_disconnect() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass
        client_left.set()
        # Not run_in_threadpool: its workers may all be waiting for a first
        # chunk, this one's included.
        await asyncio.to_thread(processes.close)

    watcher = asyncio.create_task(close_on_disconnect())
    first_chunk = None
    try:
        first_chunk = await run_in_threadpool(_start_stream, stream)
    except Exception:
        # Whatever the killed pipeline raised is our own doing.
        if not client_left.is_set():
            raise
    finally:
        if client_left.is_set():
            first_chunk = None
        watcher.cancel()
        # The response reads from the same receive() next.
        await asyncio.wait([watcher])
        # The watcher may have been cancelled before its close() began, and
        # a cancelled request ends the wait but not the worker thread.
        if first_chunk is None:
            await asyncio.to_thread(processes.close)
    return first_chunk


def _start_stream(stream: Generator[bytes]) -> bytes:
    """Pull the first chunk so failures happen before the headers do.

    ``stream_download`` is a generator function: calling it runs none of
    its body, so a yt-dlp failure would otherwise surface only after
    StreamingResponse has already written a 200 status line, leaving no
    way to send the error envelope. Advancing it once here moves that
    failure into the caller's try/except.

    Raises:
        VideoNotFoundError: If the download produced no data at all.
        YouTubeError: For any other download failure.
    """
    try:
        return next(stream)
    except StopIteration:
        raise VideoNotFoundError("The download produced no data.") from None
