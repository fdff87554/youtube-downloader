"""API endpoints for video and playlist information."""

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from app.limiter import limiter
from app.routers.shared import (
    AGE_RESTRICTED_MESSAGE,
    BOT_CHECK_MESSAGE,
    FORMAT_UNAVAILABLE_MESSAGE,
    UNSUPPORTED_URL_MESSAGE,
    error_response,
)
from app.schemas.video import ErrorEnvelope, PlaylistInfo, VideoInfo
from app.services.youtube import (
    AgeRestrictedError,
    BotCheckError,
    FormatUnavailableError,
    InvalidURLError,
    PlaylistTooLargeError,
    UnsupportedURLError,
    VideoNotFoundError,
    YouTubeError,
    extract_playlist_info,
    extract_video_info,
    is_playlist_url,
    normalize_youtube_url,
)

router = APIRouter(prefix="/api", tags=["info"])


@router.get(
    "/info",
    response_model=VideoInfo | PlaylistInfo,
    responses={
        400: {"model": ErrorEnvelope},
        403: {"model": ErrorEnvelope},
        404: {"model": ErrorEnvelope},
        500: {"model": ErrorEnvelope},
        503: {"model": ErrorEnvelope},
    },
)
@limiter.limit("30/minute")
def get_info(
    request: Request,
    url: str = Query(..., description="YouTube video or playlist URL"),
) -> VideoInfo | PlaylistInfo | JSONResponse:
    """Retrieve metadata for a YouTube video or playlist.

    Declared sync on purpose: yt-dlp extraction is blocking network
    I/O, and FastAPI runs sync endpoints in a worker thread. As an
    ``async def`` it ran on the single event loop instead, so one
    metadata request froze every other request -- including in-flight
    downloads -- for its whole duration.

    Args:
        url: YouTube video or playlist URL.

    Returns:
        VideoInfo for single videos, PlaylistInfo for playlists.
    """
    try:
        url = normalize_youtube_url(url)
        if is_playlist_url(url):
            return extract_playlist_info(url)
        return extract_video_info(url)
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
    except PlaylistTooLargeError as e:
        # The message names the limit, so the caller can act on it.
        return error_response(400, "playlist_too_large", str(e))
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
            "The requested video or playlist is not available.",
            detail=str(e),
        )
    except YouTubeError as e:
        return error_response(
            500,
            "extraction_error",
            "Could not process this URL. Please try a different one.",
            detail=str(e),
        )
