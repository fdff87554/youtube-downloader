"""Pydantic models for video metadata and format information."""

from pydantic import BaseModel


class VideoFormat(BaseModel):
    """A single available format for a video."""

    format_id: str
    ext: str
    quality: str
    has_video: bool
    has_audio: bool
    filesize_approx: int | None = None  # bytes


class VideoInfo(BaseModel):
    """Metadata for a single YouTube video."""

    video_id: str
    title: str
    thumbnail: str
    duration: int  # seconds
    uploader: str
    formats: list[VideoFormat]


class PlaylistEntry(BaseModel):
    """Summary of a single video within a playlist."""

    video_id: str
    title: str
    duration: int  # seconds
    thumbnail: str


class PlaylistInfo(BaseModel):
    """Metadata for a YouTube playlist."""

    playlist_id: str
    title: str
    uploader: str
    video_count: int
    entries: list[PlaylistEntry]


class ErrorResponse(BaseModel):
    """Unified error response format."""

    code: str
    message: str


class ErrorEnvelope(BaseModel):
    """Wrapper for error responses."""

    error: ErrorResponse
