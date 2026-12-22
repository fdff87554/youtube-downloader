"""Shared utilities for API routers."""

import logging
import os

from fastapi.responses import JSONResponse

from app.services.youtube import (
    AgeRestrictedError,
    BotCheckError,
    FormatUnavailableError,
    InvalidURLError,
    LiveStreamError,
    PlaylistTooLargeError,
    ServiceBusyError,
    UnsupportedURLError,
    VideoNotFoundError,
    YouTubeError,
)

logger = logging.getLogger(__name__)

# Failures both endpoints answer the same way: status, code and the message
# the client sees. The upstream text only goes to the log.
_ERROR_RESPONSES: dict[type[YouTubeError], tuple[int, str, str]] = {
    FormatUnavailableError: (
        400,
        "format_unavailable",
        "This video is not available in the quality you asked for. "
        "Try a different quality.",
    ),
    UnsupportedURLError: (
        400,
        "unsupported_url",
        "This YouTube URL is not a video or playlist that can be downloaded. "
        "Check the link and try again.",
    ),
    LiveStreamError: (
        400,
        "live_stream",
        "This live stream cannot be downloaded yet. "
        "Try again a few hours after it has ended.",
    ),
    # The service never signs in, so no retry or other quality helps.
    AgeRestrictedError: (
        403,
        "age_restricted",
        "YouTube requires a signed-in, age-verified account for this video, "
        "and this service does not sign in.",
    ),
    ServiceBusyError: (
        503,
        "busy",
        "The service is busy right now. Please try again in a few minutes.",
    ),
    # 503: the request and the video are fine. YouTube has flagged this
    # deployment's IP, so a later attempt may work.
    BotCheckError: (
        503,
        "bot_check",
        "YouTube is currently refusing automated requests from this server. "
        "Try again later, or ask the operator to check the service.",
    ),
}


def youtube_error_response(
    error: YouTubeError,
    *,
    not_found_message: str,
    failure_code: str,
    failure_message: str,
) -> JSONResponse:
    """Answer a service error; the keywords are what each endpoint words itself."""
    # These two are written for the caller, limit included.
    if isinstance(error, InvalidURLError):
        return error_response(400, "invalid_url", str(error))
    if isinstance(error, PlaylistTooLargeError):
        return error_response(400, "playlist_too_large", str(error))
    if isinstance(error, VideoNotFoundError):
        return error_response(404, "not_found", not_found_message, detail=str(error))
    status, code, message = _ERROR_RESPONSES.get(
        type(error), (500, failure_code, failure_message)
    )
    return error_response(status, code, message, detail=str(error))


def error_response(
    status_code: int,
    code: str,
    message: str,
    detail: str | None = None,
) -> JSONResponse:
    """Build a unified error response.

    The client always sees ``message`` (a user-safe description) in the
    standard envelope. ``detail`` carries the raw upstream error text
    (e.g. yt-dlp output) and is logged for operators; it is only
    surfaced to the client when ``DEBUG=true`` so production responses
    do not leak internal information.

    Args:
        status_code: HTTP status code.
        code: Machine-readable error code.
        message: Human-readable, user-safe error description.
        detail: Optional raw error text for logs / debug responses.

    Returns:
        JSONResponse with the standard error envelope.
    """
    if detail:
        logger.warning("%s (code=%s): %s", message, code, detail)
    debug = os.environ.get("DEBUG", "false").lower() == "true"
    body_message = detail if debug and detail else message
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": body_message}},
    )
