"""API endpoints for video and playlist information."""

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from app.limiter import limiter
from app.routers.shared import youtube_error_response
from app.schemas.video import ErrorEnvelope, PlaylistInfo, VideoInfo
from app.services.youtube import (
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
        429: {"model": ErrorEnvelope},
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
    except YouTubeError as e:
        return youtube_error_response(
            e,
            not_found_message="The requested video or playlist is not available.",
            failure_code="extraction_error",
            failure_message="Could not process this URL. Please try a different one.",
        )
