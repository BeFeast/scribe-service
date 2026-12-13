"""Real ffprobe/ffmpeg validation + archival transcode (#408).

Exercises the actual binaries against tiny synthetic media generated with
ffmpeg's lavfi sources. Skipped when ffmpeg/ffprobe are not on PATH.
"""
from __future__ import annotations

import shutil
import subprocess

import pytest

from scribe.pipeline import ffmpeg

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)


def _make_video(path):
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-shortest", str(path),
        ],
        check=True,
    )


def _make_audio(path):
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            str(path),
        ],
        check=True,
    )


def _make_video_only(path):
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=1",
            "-an", str(path),
        ],
        check=True,
    )


def test_probe_video_has_video_and_audio(tmp_path):
    src = tmp_path / "clip.mp4"
    _make_video(src)
    probe = ffmpeg.probe_media(src)
    assert probe.has_video is True
    assert probe.has_audio is True
    assert probe.duration_seconds == 1


def test_probe_audio_only(tmp_path):
    src = tmp_path / "clip.mp3"
    _make_audio(src)
    probe = ffmpeg.probe_media(src)
    assert probe.has_video is False
    assert probe.has_audio is True


def test_probe_video_only_reports_no_audio(tmp_path):
    src = tmp_path / "silent.mp4"
    _make_video_only(src)
    probe = ffmpeg.probe_media(src)
    assert probe.has_video is True
    assert probe.has_audio is False


def test_to_wav_rejects_video_only_with_actionable_error(tmp_path):
    src = tmp_path / "silent.mp4"
    dest = tmp_path / "audio.wav"
    _make_video_only(src)

    with pytest.raises(ffmpeg.FfmpegError, match="summarizes speech audio only"):
        ffmpeg.to_wav_16k_mono(src, dest)

    assert not dest.exists()


@pytest.mark.parametrize(("filename", "make_media"), [
    ("clip.mp4", _make_video),
    ("clip.mp3", _make_audio),
])
def test_to_wav_accepts_media_with_audio(tmp_path, filename, make_media):
    src = tmp_path / filename
    dest = tmp_path / "audio.wav"
    make_media(src)

    ffmpeg.to_wav_16k_mono(src, dest)

    probe = ffmpeg.probe_media(dest)
    assert probe.has_audio is True
    assert probe.has_video is False


def test_probe_rejects_non_media(tmp_path):
    src = tmp_path / "notmedia.bin"
    src.write_bytes(b"this is definitely not a media file" * 10)
    with pytest.raises(ffmpeg.FfmpegError):
        ffmpeg.probe_media(src)


def test_transcode_archival_video(tmp_path):
    src = tmp_path / "clip.mp4"
    _make_video(src)
    out = tmp_path / "archive.mp4"
    ffmpeg.transcode_archival_video(src, out)
    assert out.is_file() and out.stat().st_size > 0
    # Output is real, probeable media with a video stream.
    assert ffmpeg.probe_media(out).has_video is True


def test_transcode_archival_audio(tmp_path):
    src = tmp_path / "clip.mp3"
    _make_audio(src)
    out = tmp_path / "archive.opus"
    ffmpeg.transcode_archival_audio(src, out)
    assert out.is_file() and out.stat().st_size > 0
    probe = ffmpeg.probe_media(out)
    assert probe.has_audio is True
    assert probe.has_video is False


@pytest.mark.parametrize(("filename", "expected_ct"), [
    ("clip.mp3", "audio/mpeg"),
    ("clip.webm", "audio/webm"),
    ("clip.m4a", "audio/mp4"),
])
def test_prepare_upload_chunks_passes_through_small_audio_without_ffmpeg(
    tmp_path, monkeypatch, filename, expected_ct
):
    src = tmp_path / filename
    src.write_bytes(b"small-audio-payload")

    def fail_encode(*_a, **_k):
        raise AssertionError("ffmpeg should not run for small audio-only direct upload")

    monkeypatch.setattr(ffmpeg, "_encode_opus", fail_encode)
    chunks = ffmpeg.prepare_upload_chunks(
        src, tmp_path / "out", max_bytes=10 * 1024 * 1024, compress_over_bytes=1024 * 1024,
    )
    assert len(chunks) == 1
    assert chunks[0].path == src
    assert chunks[0].content_type == expected_ct
    assert chunks[0].offset_seconds == 0.0


def test_prepare_upload_chunks_encodes_video_container_even_under_threshold(tmp_path):
    src = tmp_path / "clip.mp4"
    _make_video(src)
    chunks = ffmpeg.prepare_upload_chunks(
        src,
        tmp_path / "out",
        max_bytes=50 * 1024 * 1024,
        compress_over_bytes=50 * 1024 * 1024,
        has_video=True,
    )
    assert len(chunks) == 1
    assert chunks[0].path.suffix == ".ogg"
    assert chunks[0].content_type == "audio/ogg"
    probe = ffmpeg.probe_media(chunks[0].path)
    assert probe.has_audio is True
    assert probe.has_video is False


def test_prepare_upload_chunks_encodes_oversize_audio_directly_to_opus(tmp_path):
    src = tmp_path / "clip.mp3"
    _make_audio(src)
    chunks = ffmpeg.prepare_upload_chunks(
        src,
        tmp_path / "out",
        max_bytes=50 * 1024 * 1024,
        compress_over_bytes=1,
    )
    assert len(chunks) == 1
    assert chunks[0].path.suffix == ".ogg"
    assert chunks[0].content_type == "audio/ogg"
    probe = ffmpeg.probe_media(chunks[0].path)
    assert probe.has_audio is True
    assert probe.has_video is False
