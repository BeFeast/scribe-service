"""ffmpeg audio normalization — single pass to 16 kHz mono wav for whisper.

Input may be any audio or video container (the downloader's audio-first
selector, `downloader.audio_format_selector`, can yield m4a/webm/opus audio or, as a fallback, a small video file).
`-vn` drops any video stream; `-ar 16000 -ac 1` is what faster-whisper wants.

For uploaded sources (#408) this module also validates the upload with ffprobe
before it enters the pipeline and transcodes the downscaled archival copy that
is stored in R2 — a 480p H.264/AAC mp4 for video, an Opus file for audio-only.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path


class FfmpegError(RuntimeError):
    pass


NO_AUDIO_STREAM_MESSAGE = (
    "media has no decodable audio stream; Scribe summarizes speech audio only"
)


def to_wav_16k_mono(src: Path, dest: Path) -> Path:
    """Resample `src` to a 16 kHz mono wav at `dest`. Returns `dest`."""
    # This is the shared normalization boundary for uploads, Telegram media,
    # and URL downloads. Keep the guard here as defense in depth even though
    # upload routes validate before enqueueing: a video-only container plus
    # ffmpeg's ``-vn`` otherwise fails with the opaque "no stream" stderr.
    if not probe_media(src).has_audio:
        raise FfmpegError(NO_AUDIO_STREAM_MESSAGE)

    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(src), "-vn", "-ar", "16000", "-ac", "1", str(dest),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise FfmpegError(f"ffmpeg failed (rc={proc.returncode}):\n{proc.stderr[-1500:]}")
    if not dest.is_file() or dest.stat().st_size == 0:
        raise FfmpegError(f"ffmpeg produced no output at {dest}")
    return dest


@dataclass(frozen=True)
class MediaProbe:
    """Result of ffprobe on an uploaded source (#408)."""

    has_video: bool
    has_audio: bool
    duration_seconds: int | None


def probe_media(src: Path) -> MediaProbe:
    """Validate `src` is a real media file and report its stream shape.

    Raises :class:`FfmpegError` when ffprobe fails or the file has neither an
    audio nor a (non-cover-art) video stream — this is the pre-transcribe gate
    that rejects corrupt/non-media uploads with a clear error. Cover-art image
    streams (``disposition.attached_pic``) are ignored so an mp3 with embedded
    album art is treated as audio-only, not video.
    """
    proc = subprocess.run(
        [
            "ffprobe", "-hide_banner", "-loglevel", "error",
            "-print_format", "json", "-show_streams", "-show_format", str(src),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise FfmpegError(f"ffprobe failed (rc={proc.returncode}):\n{proc.stderr[-1500:]}")
    try:
        info = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise FfmpegError("ffprobe returned invalid JSON") from exc

    has_video = False
    has_audio = False
    for stream in info.get("streams", []):
        codec_type = stream.get("codec_type")
        if codec_type == "audio":
            has_audio = True
        elif codec_type == "video":
            # Skip attached cover art / thumbnails so audio-only files with
            # embedded artwork are not mistaken for video.
            if not (stream.get("disposition") or {}).get("attached_pic"):
                has_video = True

    if not has_audio and not has_video:
        raise FfmpegError("upload has no decodable audio or video stream")

    duration_seconds: int | None = None
    raw_duration = (info.get("format") or {}).get("duration")
    try:
        if raw_duration is not None:
            duration_seconds = int(float(raw_duration))
    except (TypeError, ValueError):
        duration_seconds = None

    return MediaProbe(has_video=has_video, has_audio=has_audio, duration_seconds=duration_seconds)


def transcode_archival_video(src: Path, dest: Path) -> Path:
    """Transcode `src` to a 480p H.264/AAC mp4 archival copy at `dest` (#408).

    ~200-350 MB/h. `-vf scale=-2:480` caps height at 480p (width auto, kept
    even for H.264). `+faststart` moves the moov atom to the front so the R2
    object streams/seeks over HTTP.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(src),
            "-vf", "scale=-2:480",
            "-c:v", "libx264", "-crf", "28", "-preset", "slow",
            "-c:a", "aac", "-b:a", "64k",
            "-movflags", "+faststart",
            str(dest),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise FfmpegError(f"archival video transcode failed (rc={proc.returncode}):\n{proc.stderr[-1500:]}")
    if not dest.is_file() or dest.stat().st_size == 0:
        raise FfmpegError(f"archival video transcode produced no output at {dest}")
    return dest


def transcode_archival_audio(src: Path, dest: Path) -> Path:
    """Transcode `src` to a low-bitrate Opus archival copy at `dest` (#408).

    Audio-only uploads skip the video stage entirely; 40 kbps Opus keeps voice
    intelligible at a tiny footprint.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(src), "-vn",
            "-c:a", "libopus", "-b:a", "40k",
            str(dest),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise FfmpegError(f"archival audio transcode failed (rc={proc.returncode}):\n{proc.stderr[-1500:]}")
    if not dest.is_file() or dest.stat().st_size == 0:
        raise FfmpegError(f"archival audio transcode produced no output at {dest}")
    return dest


@dataclass(frozen=True)
class UploadChunk:
    """One audio file to POST to a hosted transcription API.

    `offset_seconds` is where the chunk starts in the original audio; chunks
    are contiguous and non-overlapping, in playback order.
    """

    path: Path
    content_type: str
    offset_seconds: float


def _encode_opus(src: Path, dest: Path, *, bitrate_kbps: int,
                 start: float | None = None, length: float | None = None) -> Path:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(src)]
    if length is not None:
        cmd += ["-t", f"{length:.3f}"]
    cmd += [
        "-vn", "-ac", "1", "-ar", "16000",
        "-c:a", "libopus", "-b:a", f"{bitrate_kbps}k", "-application", "voip",
        str(dest),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise FfmpegError(f"opus encode failed (rc={proc.returncode}):\n{proc.stderr[-1500:]}")
    if not dest.is_file() or dest.stat().st_size == 0:
        raise FfmpegError(f"opus encode produced no output at {dest}")
    return dest


_DIRECT_UPLOAD_CONTENT_TYPES: dict[str, str] = {
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".webm": "audio/webm",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
}


def prepare_upload_chunks(
    src: Path,
    workdir: Path,
    *,
    max_bytes: int,
    bitrate_kbps: int = 32,
    compress_over_bytes: int | None = None,
    has_video: bool = False,
    duration_seconds: int | float | None = None,
) -> list[UploadChunk]:
    """Fit `src` under a hosted API's per-request upload limit.

    * Audio-only inputs in a container accepted directly by hosted APIs
      (`.wav`, `.ogg`, `.webm`, `.m4a`, `.mp3`, `.flac`) that are already
      within `compress_over_bytes` / `max_bytes` are sent as-is (no ffmpeg).
    * Otherwise `src` is encoded in a single pass to mono 16 kHz Opus
      (~0.24 MB/min at 32 kbps, so a 25 MB limit holds ~1.7 h of audio in
      one request), stripping any video stream with `-vn`.
    * If even the Opus file is too large, the audio is cut into equal
      contiguous time slices, each encoded directly from `src`, sized so
      every slice lands under ~90% of the limit.

    `compress_over_bytes` (default: `max_bytes`) lowers the size above which
    the input is re-encoded even though it would fit, to keep uploads small.
    """
    threshold = max_bytes if compress_over_bytes is None else min(compress_over_bytes, max_bytes)
    direct_content_type = None if has_video else _DIRECT_UPLOAD_CONTENT_TYPES.get(src.suffix.lower())
    if direct_content_type is not None and (max_bytes <= 0 or src.stat().st_size <= threshold):
        return [UploadChunk(path=src, content_type=direct_content_type, offset_seconds=0.0)]

    workdir.mkdir(parents=True, exist_ok=True)
    whole = _encode_opus(src, workdir / "upload.ogg", bitrate_kbps=bitrate_kbps)
    size = whole.stat().st_size
    if max_bytes <= 0 or size <= max_bytes:
        return [UploadChunk(path=whole, content_type="audio/ogg", offset_seconds=0.0)]

    duration = float(duration_seconds) if duration_seconds and duration_seconds > 0 else probe_media(src).duration_seconds
    if not duration:
        raise FfmpegError("cannot split audio for upload: unknown duration")
    target = max_bytes * 0.9
    count = max(2, int(-(-size // target)))  # ceil
    slice_secs = duration / count + 1.0
    chunks: list[UploadChunk] = []
    start = 0.0
    index = 0
    while start < duration:
        dest = workdir / f"upload-{index:03d}.ogg"
        _encode_opus(src, dest, bitrate_kbps=bitrate_kbps, start=start, length=slice_secs)
        if dest.stat().st_size > max_bytes:
            raise FfmpegError(
                f"audio slice {index} is {dest.stat().st_size} bytes, over the {max_bytes} upload limit"
            )
        chunks.append(UploadChunk(path=dest, content_type="audio/ogg", offset_seconds=start))
        start += slice_secs
        index += 1
    whole.unlink(missing_ok=True)
    return chunks
