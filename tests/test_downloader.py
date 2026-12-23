"""Tests for scribe.pipeline.downloader URL keys and yt-dlp metadata handling."""
from __future__ import annotations

import json
import logging
import os
import stat
import subprocess
from pathlib import Path

import pytest

from scribe.config import settings
from scribe.pipeline import downloader
from scribe.pipeline.downloader import (
    REASON_BOTWALL_TRANSIENT,
    REASON_DOWNLOAD_TIMEOUT,
    REASON_MEDIA_403_TRANSIENT,
    REASON_NEEDS_COOKIES,
    REASON_OTHER,
    REASON_POST_LIVE_PROCESSING,
    REASON_STREAM_LIVE,
    REASON_STREAM_UPCOMING,
    REASON_TOO_LARGE,
    REASON_UNAVAILABLE,
    DownloadError,
    classify_ytdlp_failure,
    extract_video_id,
)

VALID_COOKIES = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tLOGIN_INFO\topaque-value\n"
)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.youtube.com/watch?v=jNQXAC9IVRw", "jNQXAC9IVRw"),
        ("https://youtube.com/watch?v=jNQXAC9IVRw", "jNQXAC9IVRw"),
        ("https://m.youtube.com/watch?v=jNQXAC9IVRw", "jNQXAC9IVRw"),
        ("https://youtu.be/jNQXAC9IVRw", "jNQXAC9IVRw"),
        ("https://www.youtube.com/shorts/abcDEF12345", "abcDEF12345"),
        ("https://www.youtube.com/embed/jNQXAC9IVRw", "jNQXAC9IVRw"),
        # extra query params, timestamps, share params — regex only cares about the v= match
        ("https://www.youtube.com/watch?v=jNQXAC9IVRw&t=42s&feature=share", "jNQXAC9IVRw"),
        # underscore + dash legal in video ids
        ("https://youtu.be/_-AbCdEf123", "_-AbCdEf123"),
    ],
)
def test_extract_video_id_valid(url: str, expected: str) -> None:
    assert extract_video_id(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url at all",
        "https://www.youtube.com/",
        "https://www.youtube.com/watch",  # no v= param
        "https://youtu.be/",  # no path
        # 10 chars — regex requires exactly 11
        "https://www.youtube.com/watch?v=tooShort10",
        # supported in YouTube but NOT in our regex — explicit so failure mode is obvious
        "https://www.youtube.com/v/jNQXAC9IVRw",
        "https://www.youtube.com/live/jNQXAC9IVRw",
    ],
)
def test_extract_video_id_invalid_raises(url: str) -> None:
    with pytest.raises(DownloadError):
        extract_video_id(url)


def test_initial_video_key_accepts_non_youtube_url() -> None:
    first = downloader.initial_video_key("https://x.com/i/status/2057105488165163198")
    second = downloader.initial_video_key("https://x.com/i/status/2057105488165163198")
    assert first == second
    assert first.startswith("pending:")


def test_normalized_video_key_keeps_youtube_dedup_shape() -> None:
    assert downloader.normalized_video_key("Youtube", "jNQXAC9IVRw") == "jNQXAC9IVRw"


def test_normalized_video_key_qualifies_non_youtube_provider() -> None:
    assert downloader.normalized_video_key("Twitter", "2057105488165163198") == "twitter:2057105488165163198"


def _single_pass_stdout(info: dict, media_path: Path | None = None) -> str:
    lines = [f"SCRIBE_META:{json.dumps(info)}"]
    if media_path is not None:
        lines.append(f"SCRIBE_FILE:{media_path}")
    return "\n".join(lines) + "\n"


def test_download_audio_uses_ytdlp_extractor_key_for_non_youtube(tmp_path, monkeypatch) -> None:
    media = tmp_path / "audio.m4a"
    media.write_text("audio", encoding="utf-8")

    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(
            args,
            0,
            stdout=_single_pass_stdout(
                {
                    "extractor_key": "Twitter",
                    "id": "2057105488165163198",
                    "title": "tweet video",
                    "duration": 12.4,
                },
                media,
            ),
            stderr="",
        )

    monkeypatch.setattr(downloader, "_run_ytdlp", fake_run)

    result = downloader.download_audio("https://x.com/i/status/2057105488165163198", tmp_path)

    assert result.video_id == "twitter:2057105488165163198"
    assert result.title == "tweet video"
    assert result.duration_seconds == 12
    assert result.audio_path == media


def _fake_ytdlp_success(media_path):
    def run(args, **kwargs):
        return subprocess.CompletedProcess(
            args,
            0,
            stdout=_single_pass_stdout(
                {
                    "extractor_key": "Youtube",
                    "id": "jNQXAC9IVRw",
                    "title": "ok",
                    "duration": 10,
                },
                media_path,
            ),
            stderr="",
        )

    return run


def test_download_audio_without_pot_base_url_omits_bgutil_extractor_arg(tmp_path, monkeypatch) -> None:
    media = tmp_path / "audio.m4a"
    media.write_text("audio", encoding="utf-8")
    seen: list[list[str]] = []

    fake = _fake_ytdlp_success(media)

    def capture(args, **kwargs):
        seen.append(list(args))
        return fake(args)

    monkeypatch.setattr(downloader, "_run_ytdlp", capture)

    downloader.download_audio("https://youtu.be/jNQXAC9IVRw", tmp_path)

    assert len(seen) == 1
    for args in seen:
        # No bgutil extractor-args at all when pot_base_url is unset.
        assert not any("youtubepot-bgutilhttp" in a for a in args)


def test_download_audio_with_pot_base_url_passes_bgutil_extractor_arg(tmp_path, monkeypatch) -> None:
    media = tmp_path / "audio.m4a"
    media.write_text("audio", encoding="utf-8")
    seen: list[list[str]] = []

    fake = _fake_ytdlp_success(media)

    def capture(args, **kwargs):
        seen.append(list(args))
        return fake(args)

    monkeypatch.setattr(downloader, "_run_ytdlp", capture)

    downloader.download_audio(
        "https://youtu.be/jNQXAC9IVRw",
        tmp_path,
        pot_base_url="http://scribe-pot:4416",
    )

    assert len(seen) == 1
    expected = "youtubepot-bgutilhttp:base_url=http://scribe-pot:4416"
    for args in seen:
        idx_flags = [i for i, a in enumerate(args) if a == "--extractor-args"]
        flag_values = [args[i + 1] for i in idx_flags]
        assert expected in flag_values
        # The player-client list is a separate --extractor-args value.
        assert "youtube:player_client=default,web_embedded" in flag_values


def test_base_args_keep_default_player_clients_first(monkeypatch) -> None:
    """Fallback clients go behind yt-dlp's defaults, never instead of them
    (#430 — a pin without `default` drew deterministic media 403s)."""
    prefix = "youtube:player_client="

    def clients(args: list[str]) -> list[str]:
        values = [args[i + 1] for i, a in enumerate(args) if a == "--extractor-args"]
        return [v.removeprefix(prefix) for v in values if v.startswith(prefix)]

    assert clients(downloader._base_args("deno")) == ["default,web_embedded"]

    # Empty leaves the choice to yt-dlp.
    monkeypatch.setattr(settings, "ytdlp_player_clients", "")
    assert clients(downloader._base_args("deno")) == []


def test_botwall_wins_over_failed_n_challenge_of_the_fallback_client() -> None:
    """Both can show up in one run; the bot wall is the retryable one."""
    stderr = (
        "WARNING: [youtube] BJIQvpRho4w: n challenge solving failed: Some formats may be missing.\n"
        "ERROR: [youtube] BJIQvpRho4w: Sign in to confirm you\u2019re not a bot.\n"
    )
    assert downloader.classify_ytdlp_failure(stderr) == REASON_BOTWALL_TRANSIENT


def test_download_audio_without_cookies_omits_cookies_flag(tmp_path, monkeypatch) -> None:
    media = tmp_path / "audio.m4a"
    media.write_text("audio", encoding="utf-8")
    seen: list[list[str]] = []

    fake = _fake_ytdlp_success(media)

    def capture(args, **kwargs):
        seen.append(list(args))
        return fake(args)

    monkeypatch.setattr(downloader, "_run_ytdlp", capture)

    downloader.download_audio("https://youtu.be/jNQXAC9IVRw", tmp_path)

    assert len(seen) == 1
    for args in seen:
        assert "--cookies" not in args


def test_download_audio_with_cookies_writes_0600_temp_and_passes_flag(tmp_path, monkeypatch) -> None:
    media = tmp_path / "audio.m4a"
    media.write_text("audio", encoding="utf-8")
    seen_paths: list[str] = []

    fake = _fake_ytdlp_success(media)

    def capture(args, **kwargs):
        # Capture the cookies arg and snapshot its mode/contents *during*
        # the download — the single yt-dlp call must see the 0600 temp file.
        idx = args.index("--cookies")
        cookie_path = args[idx + 1]
        seen_paths.append(cookie_path)
        st = os.stat(cookie_path)
        # 0600 — owner-only read/write, no group/other bits.
        assert stat.S_IMODE(st.st_mode) == 0o600
        with open(cookie_path, encoding="utf-8") as fh:
            assert fh.read() == VALID_COOKIES
        return fake(args)

    monkeypatch.setattr(downloader, "_run_ytdlp", capture)

    downloader.download_audio(
        "https://youtu.be/jNQXAC9IVRw", tmp_path, cookies=VALID_COOKIES
    )

    assert len(seen_paths) == 1
    # The temp is gone after download_audio returned.
    assert not os.path.exists(seen_paths[0])


def test_download_audio_accepts_direct_media_url(tmp_path, monkeypatch) -> None:
    # A direct HTTP(S) media URL flows through the same path as YouTube and
    # produces the same DownloadResult shape (#416).
    media = tmp_path / "clip.mp4"
    media.write_text("video", encoding="utf-8")

    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(
            args,
            0,
            stdout=_single_pass_stdout(
                {
                    "extractor_key": "generic",
                    "id": "clip",
                    "title": "clip.mp4",
                    "duration": 42,
                },
                media,
            ),
            stderr="",
        )

    monkeypatch.setattr(downloader, "_run_ytdlp", fake_run)

    result = downloader.download_audio(
        "https://cdn.example.com/media/clip.mp4", tmp_path
    )

    assert result.audio_path == media
    assert result.title == "clip.mp4"
    assert result.duration_seconds == 42


def test_download_audio_passes_max_filesize(tmp_path, monkeypatch) -> None:
    media = tmp_path / "audio.m4a"
    media.write_text("audio", encoding="utf-8")
    seen: list[list[str]] = []

    fake = _fake_ytdlp_success(media)

    def capture(args, **kwargs):
        seen.append(list(args))
        return fake(args)

    monkeypatch.setattr(downloader, "_run_ytdlp", capture)

    downloader.download_audio(
        "https://youtu.be/jNQXAC9IVRw", tmp_path, max_bytes=1234
    )

    assert len(seen) == 1
    idx = seen[0].index("--max-filesize")
    assert seen[0][idx + 1] == "1234"


def test_download_audio_disables_max_filesize_when_non_positive(tmp_path, monkeypatch) -> None:
    media = tmp_path / "audio.m4a"
    media.write_text("audio", encoding="utf-8")
    seen: list[list[str]] = []

    fake = _fake_ytdlp_success(media)

    def capture(args, **kwargs):
        seen.append(list(args))
        return fake(args)

    monkeypatch.setattr(downloader, "_run_ytdlp", capture)

    downloader.download_audio("https://youtu.be/jNQXAC9IVRw", tmp_path, max_bytes=0)

    assert len(seen) == 1
    assert "--max-filesize" not in seen[0]


@pytest.mark.parametrize("in_stdout", [False, True])
def test_download_audio_raises_too_large_on_oversize_abort(
    tmp_path, monkeypatch, in_stdout: bool
) -> None:
    # yt-dlp can abort an oversize download with rc=0, emitting the max-filesize
    # notice (to stdout with --no-quiet or to stderr) and printing no filepath.
    # That must surface as a typed too_large error (#416).
    notice = "[download] File is larger than max-filesize (9e9 bytes > 100 bytes). Aborting."
    meta = _single_pass_stdout({"extractor_key": "generic", "id": "big", "title": "big", "duration": 1})

    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(
            args,
            0,
            stdout=f"{meta}{notice}\n" if in_stdout else meta,
            stderr="" if in_stdout else notice,
        )

    monkeypatch.setattr(downloader, "_run_ytdlp", fake_run)

    with pytest.raises(DownloadError) as excinfo:
        downloader.download_audio(
            "https://cdn.example.com/big.mp4", tmp_path, max_bytes=100
        )
    assert excinfo.value.reason == REASON_TOO_LARGE


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        # Bot-wall — transient soft-ban that the backoff path is designed for.
        (
            "ERROR: [youtube] dQw4w9WgXcQ: Sign in to confirm you're not a bot. "
            "Use --cookies-from-browser or --cookies for the authentication. "
            "See https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp",
            REASON_BOTWALL_TRANSIENT,
        ),
        (
            "ERROR: [youtube] abcDEFghij1: LOGIN_REQUIRED: Sign in to confirm "
            "you're not a bot.",
            REASON_BOTWALL_TRANSIENT,
        ),
        # Age/sign-in/members gating — cookies would lift this.
        (
            "ERROR: [youtube] xxxxxxxxxxx: Sign in to confirm your age. "
            "This video may be inappropriate for some users.",
            REASON_NEEDS_COOKIES,
        ),
        (
            "ERROR: [youtube] yyyyyyyyyyy: Join this channel to get access to "
            "members-only content.",
            REASON_NEEDS_COOKIES,
        ),
        # Permanently unavailable — not retryable, not unlockable with cookies.
        (
            "ERROR: [youtube] zzzzzzzzzzz: Private video. Sign in if you've "
            "been granted access to this video",
            REASON_UNAVAILABLE,
        ),
        (
            "ERROR: [youtube] qqqqqqqqqqq: Video unavailable. This video has "
            "been removed by the uploader",
            REASON_UNAVAILABLE,
        ),
        (
            "ERROR: [youtube] wwwwwwwwwww: The uploader has not made this "
            "video available in your country",
            REASON_UNAVAILABLE,
        ),
        # Oversize media — a hard size abort no retry/cookie can change (#416).
        (
            "ERROR: File is larger than max-filesize "
            "(3221225472 bytes > 2147483648 bytes). Aborting.",
            REASON_TOO_LARGE,
        ),
        # Transient CDN 403 on the media payload — retried like the bot wall
        # (#430, jobs 500/502 on 2026-08-11).
        (
            "ERROR: unable to download video data: HTTP Error 403: Forbidden",
            REASON_MEDIA_403_TRANSIENT,
        ),
        # Everything else.
        ("ERROR: unable to download webpage: HTTP Error 500", REASON_OTHER),
        ("", REASON_OTHER),
    ],
)
def test_classify_ytdlp_failure(stderr: str, expected: str) -> None:
    assert classify_ytdlp_failure(stderr) == expected


def test_run_ytdlp_retries_media_403_with_backoff(monkeypatch) -> None:
    """#430: a 403 on the signed media URL is transient — a fresh yt-dlp run
    re-extracts fresh URLs, so the loop retries instead of failing the job."""
    calls = {"n": 0}

    def fake_run(args, capture_output, text):
        calls["n"] += 1
        if calls["n"] < 2:
            return subprocess.CompletedProcess(
                args,
                1,
                stdout="",
                stderr="ERROR: unable to download video data: HTTP Error 403: Forbidden",
            )
        return subprocess.CompletedProcess(args, 0, stdout="ok\n", stderr="")

    sleeps: list[float] = []
    monkeypatch.setattr(downloader.subprocess, "run", fake_run)
    monkeypatch.setattr(downloader.time, "sleep", lambda d: sleeps.append(d))
    monkeypatch.setattr(downloader.random, "uniform", lambda a, b: 0.0)

    result = downloader._run_ytdlp(["yt-dlp", "x"])

    assert result.returncode == 0
    assert calls["n"] == 2
    assert sleeps == [8.0]


def test_run_ytdlp_retries_botwall_with_backoff(monkeypatch) -> None:
    calls = {"n": 0}

    def fake_run(args, capture_output, text):
        calls["n"] += 1
        if calls["n"] < 3:
            return subprocess.CompletedProcess(
                args, 1, stdout="", stderr="Sign in to confirm you're not a bot"
            )
        return subprocess.CompletedProcess(args, 0, stdout="ok\n", stderr="")

    sleeps: list[float] = []
    monkeypatch.setattr(downloader.subprocess, "run", fake_run)
    monkeypatch.setattr(downloader.time, "sleep", lambda d: sleeps.append(d))
    # Pin random so the test is deterministic.
    monkeypatch.setattr(downloader.random, "uniform", lambda a, b: 0.0)

    result = downloader._run_ytdlp(["yt-dlp", "x"])

    assert result.returncode == 0
    assert calls["n"] == 3
    # 8s then 16s with zero jitter.
    assert sleeps == [8.0, 16.0]


def test_run_ytdlp_does_not_retry_needs_cookies(monkeypatch) -> None:
    calls = {"n": 0}

    def fake_run(args, capture_output, text):
        calls["n"] += 1
        return subprocess.CompletedProcess(
            args, 1, stdout="", stderr="Sign in to confirm your age"
        )

    monkeypatch.setattr(downloader.subprocess, "run", fake_run)
    monkeypatch.setattr(downloader.time, "sleep", lambda d: pytest.fail("must not sleep"))

    with pytest.raises(DownloadError) as exc_info:
        downloader._run_ytdlp(["yt-dlp", "x"])

    assert exc_info.value.reason == REASON_NEEDS_COOKIES
    assert calls["n"] == 1


def test_run_ytdlp_does_not_retry_unavailable(monkeypatch) -> None:
    calls = {"n": 0}

    def fake_run(args, capture_output, text):
        calls["n"] += 1
        return subprocess.CompletedProcess(
            args, 1, stdout="", stderr="Private video"
        )

    monkeypatch.setattr(downloader.subprocess, "run", fake_run)
    monkeypatch.setattr(downloader.time, "sleep", lambda d: pytest.fail("must not sleep"))

    with pytest.raises(DownloadError) as exc_info:
        downloader._run_ytdlp(["yt-dlp", "x"])

    assert exc_info.value.reason == REASON_UNAVAILABLE
    assert calls["n"] == 1


def test_run_ytdlp_botwall_exhausts_retries_and_raises_typed_reason(monkeypatch) -> None:
    def fake_run(args, capture_output, text):
        return subprocess.CompletedProcess(
            args, 1, stdout="", stderr="Sign in to confirm you're not a bot"
        )

    monkeypatch.setattr(downloader.subprocess, "run", fake_run)
    monkeypatch.setattr(downloader.time, "sleep", lambda d: None)
    monkeypatch.setattr(downloader.random, "uniform", lambda a, b: 0.0)

    with pytest.raises(DownloadError) as exc_info:
        downloader._run_ytdlp(["yt-dlp", "x"])

    assert exc_info.value.reason == REASON_BOTWALL_TRANSIENT


def test_run_ytdlp_backoff_respects_total_cap(monkeypatch) -> None:
    """Cumulative sleep must not exceed MAX_TOTAL_BACKOFF_SECONDS."""

    def fake_run(args, capture_output, text):
        return subprocess.CompletedProcess(
            args, 1, stdout="", stderr="Sign in to confirm you're not a bot"
        )

    sleeps: list[float] = []
    monkeypatch.setattr(downloader.subprocess, "run", fake_run)
    monkeypatch.setattr(downloader.time, "sleep", lambda d: sleeps.append(d))
    monkeypatch.setattr(downloader.random, "uniform", lambda a, b: b)  # max jitter

    with pytest.raises(DownloadError):
        downloader._run_ytdlp(["yt-dlp", "x"])

    assert sum(sleeps) <= downloader.MAX_TOTAL_BACKOFF_SECONDS


def test_download_audio_with_cookies_cleans_up_on_failure(tmp_path, monkeypatch) -> None:
    seen_path: dict[str, str] = {}

    def failing(args, **kwargs):
        idx = args.index("--cookies")
        seen_path["p"] = args[idx + 1]
        # Sanity: the temp exists during the call.
        assert os.path.exists(seen_path["p"])
        raise downloader.DownloadError("simulated yt-dlp failure")

    monkeypatch.setattr(downloader, "_run_ytdlp", failing)

    with pytest.raises(downloader.DownloadError):
        downloader.download_audio(
            "https://youtu.be/jNQXAC9IVRw", tmp_path, cookies=VALID_COOKIES
        )

    assert "p" in seen_path
    assert not os.path.exists(seen_path["p"])


# --- per-stage download timeout (#346) --------------------------------------
def test_invoke_ytdlp_deadline_expired_raises_download_timeout(monkeypatch, tmp_path):
    """A yt-dlp invocation that outlives the deadline raises a typed
    DownloadError(reason=download_timeout) and SIGKILLs the process group."""
    import time as _time

    deadline = _time.monotonic() + 0.05
    with pytest.raises(DownloadError) as exc_info:
        downloader._invoke_ytdlp(["sleep", "30"], deadline)
    assert exc_info.value.reason == REASON_DOWNLOAD_TIMEOUT


def test_invoke_ytdlp_kills_process_group_on_timeout():
    """The yt-dlp process group is SIGKILLed on deadline, so the helper
    returns promptly instead of waiting the full subprocess duration."""
    import time as _time

    start = _time.monotonic()
    deadline = start + 0.05
    with pytest.raises(DownloadError):
        downloader._invoke_ytdlp(["sleep", "30"], deadline)
    elapsed = _time.monotonic() - start
    # If the process group were not killed, the fallback communicate(timeout=5)
    # would push elapsed toward ~5s. Sub-3s proves the SIGKILL landed and no
    # orphaned sleep keeps the worker pinned.
    assert elapsed < 3.0


def test_run_ytdlp_timeout_does_not_retry(monkeypatch):
    """A download timeout must not be retried as if it were a transient
    bot-wall hit — the deadline is gone, so retrying would only stall."""
    from scribe.config import settings

    monkeypatch.setattr(settings, "download_timeout_s", 0.05)

    calls = {"n": 0}

    def fake_invoke(args, deadline):
        calls["n"] += 1
        # Simulate a hang that blows past the deadline.
        raise DownloadError("download timed out", reason=REASON_DOWNLOAD_TIMEOUT)

    monkeypatch.setattr(downloader, "_invoke_ytdlp", fake_invoke)
    monkeypatch.setattr(downloader.time, "sleep", lambda _d: pytest.fail("must not sleep"))

    with pytest.raises(DownloadError) as exc_info:
        downloader._run_ytdlp(["yt-dlp", "x"], deadline=_time_deadline())

    assert exc_info.value.reason == REASON_DOWNLOAD_TIMEOUT
    assert calls["n"] == 1


def _time_deadline() -> float:
    import time as _time

    return _time.monotonic() + 1.0


def test_download_audio_timeout_raises_download_timeout_and_kills_ytdlp(monkeypatch, tmp_path):
    """End-to-end: download_audio with a tight timeout_seconds and a yt-dlp
    invocation that hangs must fail with reason=download_timeout and leave no
    orphaned yt-dlp subprocess."""
    from scribe.config import settings

    monkeypatch.setattr(settings, "download_timeout_s", 600)  # ensure default is sane

    seen_args: list[list[str]] = []

    # Force the yt-dlp invocation to hang by making _base_args emit a shell
    # sleep; the trailing yt-dlp flags become positional args to `sh -c` and
    # are ignored, so the subprocess really blocks for 30s. The real deadline
    # comes from timeout_seconds below.
    monkeypatch.setattr(
        downloader,
        "_base_args",
        lambda *_a, **_kw: ["sh", "-c", "sleep 30"],
    )

    # Wrap _invoke_ytdlp so the test fails loudly if patching is wrong.
    real_invoke = downloader._invoke_ytdlp

    def spying_invoke(args, deadline):
        seen_args.append(list(args))
        return real_invoke(args, deadline)

    monkeypatch.setattr(downloader, "_invoke_ytdlp", spying_invoke)

    with pytest.raises(DownloadError) as exc_info:
        downloader.download_audio(
            "https://youtu.be/jNQXAC9IVRw",
            tmp_path,
            timeout_seconds=0.1,
        )
    assert exc_info.value.reason == REASON_DOWNLOAD_TIMEOUT
    assert seen_args, "download_audio must have invoked yt-dlp at least once"


def test_download_audio_timeout_zero_disables_timeout(monkeypatch, tmp_path):
    """timeout_seconds=0 keeps the legacy unbounded behaviour (canary/tests)."""
    media = tmp_path / "audio.m4a"
    media.write_text("audio", encoding="utf-8")

    def fake_run(args, **kwargs):
        assert kwargs.get("deadline") is None
        return subprocess.CompletedProcess(
            args, 0,
            stdout=_single_pass_stdout(
                {"extractor_key": "Youtube", "id": "jNQXAC9IVRw", "title": "ok", "duration": 10},
                media,
            ),
            stderr="",
        )

    monkeypatch.setattr(downloader, "_run_ytdlp", fake_run)

    result = downloader.download_audio(
        "https://youtu.be/jNQXAC9IVRw", tmp_path, timeout_seconds=0
    )
    assert result.video_id == "jNQXAC9IVRw"


def _meta_dict(live_status: str | None) -> dict:
    payload: dict = {
        "extractor_key": "Youtube", "id": "zcLPGCtvgk1"[:11],
        "title": "live stream", "duration": 3399,
    }
    if live_status is not None:
        payload["live_status"] = live_status
    return payload


@pytest.mark.parametrize(
    "live_status, expected_reason, expected_hint",
    [
        ("is_live", REASON_STREAM_LIVE, "still live"),
        ("is_upcoming", REASON_STREAM_UPCOMING, "not started"),
    ],
)
def test_download_audio_fails_fast_before_media_fetch_for_live_streams(
    tmp_path, monkeypatch, live_status, expected_reason, expected_hint
) -> None:
    """#437: an upcoming/in-progress stream is rejected by --match-filter before
    any media fetch; pre_process still prints metadata so the job fails fast
    with an actionable message."""
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(args)
        assert "--match-filter" in args
        assert args[args.index("--match-filter") + 1] == downloader._LIVE_MATCH_FILTER
        return subprocess.CompletedProcess(
            args, 0, stdout=_single_pass_stdout(_meta_dict(live_status)), stderr=""
        )

    monkeypatch.setattr(downloader, "_run_ytdlp", fake_run)

    with pytest.raises(DownloadError) as exc_info:
        downloader.download_audio("https://www.youtube.com/live/zcLPGC-tvgk", tmp_path)

    assert exc_info.value.reason == expected_reason
    assert expected_hint in str(exc_info.value)
    assert len(calls) == 1


def test_download_audio_post_live_403_fails_once_with_actionable_error(
    tmp_path, monkeypatch
) -> None:
    """#437: a `post_live` VOD 403s until YouTube finishes processing —
    minutes, not the seconds backoff can bridge. One attempt, no sleeps,
    typed `post_live_processing` with a resubmit-later message (job 543,
    2026-08-19)."""
    calls = {"n": 0}

    def fake_run(args, capture_output, text):
        calls["n"] += 1
        return subprocess.CompletedProcess(
            args, 1,
            stdout=_single_pass_stdout(_meta_dict("post_live")),
            stderr="ERROR: unable to download video data: HTTP Error 403: Forbidden",
        )

    sleeps: list[float] = []
    monkeypatch.setattr(downloader.subprocess, "run", fake_run)
    monkeypatch.setattr(downloader.time, "sleep", lambda d: sleeps.append(d))

    with pytest.raises(DownloadError) as exc_info:
        downloader.download_audio(
            "https://www.youtube.com/live/zcLPGC-tvgk", tmp_path, timeout_seconds=0
        )

    assert exc_info.value.reason == REASON_POST_LIVE_PROCESSING
    assert "still processing" in str(exc_info.value)
    assert "submit the link again" in str(exc_info.value)
    assert calls["n"] == 1
    assert sleeps == []


def test_download_audio_post_live_succeeds_when_media_is_available(
    tmp_path, monkeypatch
) -> None:
    """#437: `post_live` is a hint, not a block — when YouTube already serves
    the media the download proceeds normally."""
    media = tmp_path / "audio.m4a"
    media.write_text("audio", encoding="utf-8")

    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(
            args, 0, stdout=_single_pass_stdout(_meta_dict("post_live"), media), stderr=""
        )

    monkeypatch.setattr(downloader, "_run_ytdlp", fake_run)

    result = downloader.download_audio("https://www.youtube.com/live/zcLPGC-tvgk", tmp_path)

    assert result.audio_path == media


def test_download_audio_was_live_keeps_transient_retries(tmp_path, monkeypatch) -> None:
    """A finished, fully processed recording keeps the #430 transient-retry
    behaviour — the gate only changes `post_live` and earlier lifecycles."""
    media = tmp_path / "audio.m4a"
    media.write_text("audio", encoding="utf-8")
    calls = {"n": 0}
    sleeps: list[float] = []

    def fake_invoke(args, deadline):
        calls["n"] += 1
        if calls["n"] == 1:
            return subprocess.CompletedProcess(
                args, 1,
                stdout=_single_pass_stdout(_meta_dict("was_live")),
                stderr="ERROR: unable to download video data: HTTP Error 403: Forbidden",
            )
        return subprocess.CompletedProcess(
            args, 0, stdout=_single_pass_stdout(_meta_dict("was_live"), media), stderr=""
        )

    monkeypatch.setattr(downloader, "_invoke_ytdlp", fake_invoke)
    monkeypatch.setattr(downloader.time, "sleep", lambda d: sleeps.append(d))
    monkeypatch.setattr(downloader.random, "uniform", lambda a, b: 0.0)

    result = downloader.download_audio("https://www.youtube.com/live/zcLPGC-tvgk", tmp_path)

    assert result.audio_path == media
    assert calls["n"] == 2
    assert sleeps == [8.0]


@pytest.mark.parametrize("cookies", [None, VALID_COOKIES])
def test_download_audio_single_pass_invokes_ytdlp_once(
    tmp_path, monkeypatch, cookies: str | None,
) -> None:
    """#527: public and cookie-authenticated VODs both extract metadata and
    download audio in a single yt-dlp subprocess — no second startup or
    --load-info-json round-trip."""
    url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
    info = {
        "extractor_key": "Youtube", "id": "jNQXAC9IVRw",
        "title": "Example", "duration": 1062, "live_status": "not_live",
    }
    media = tmp_path / "audio.m4a"
    media.write_bytes(b"audio")
    seen_calls: list[list[str]] = []

    def invoke(args, deadline):
        seen_calls.append(list(args))
        assert args[args.index("-f") + 1] == "ba[abr<=?96]/ba/18/best[height<=360]"
        assert args[args.index("--max-filesize") + 1] == "1234"
        assert "--no-simulate" in args
        assert "--no-quiet" in args
        assert "--no-progress" in args
        assert "--load-info-json" not in args
        assert "--skip-download" not in args
        assert args[-1] == url
        return subprocess.CompletedProcess(args, 0, _single_pass_stdout(info, media), "")

    monkeypatch.setattr(downloader, "_invoke_ytdlp", invoke)
    result = downloader.download_audio(url, tmp_path, max_bytes=1234, cookies=cookies)

    assert len(seen_calls) == 1
    assert result.audio_path == media
    assert result.title == "Example"
    assert result.duration_seconds == 1062


def test_base_args_omits_playlist_sleep_and_uses_configurable_sleep_requests(monkeypatch) -> None:
    """#527: --min/max-sleep-interval are playlist-scraping flags that added
    1-3s dead wait to every single-video download; --sleep-requests is driven
    by settings.download_sleep_requests_s (default 0.5s)."""
    from scribe.config import settings

    monkeypatch.setattr(settings, "download_sleep_requests_s", 0.5)
    args = downloader._base_args("deno")
    assert "--min-sleep-interval" not in args
    assert "--max-sleep-interval" not in args
    assert args[args.index("--sleep-requests") + 1] == "0.5"

    # Explicit 0 omits --sleep-requests entirely.
    monkeypatch.setattr(settings, "download_sleep_requests_s", 0.0)
    assert "--sleep-requests" not in downloader._base_args("deno")


def test_download_audio_single_pass_benchmark_eliminates_second_startup_and_sleep(
    tmp_path, monkeypatch
) -> None:
    """#527 timing benchmark: simulate yt-dlp startup + per-request extraction
    sleeps + playlist download sleep (scaled 10x faster for CI) and prove the
    single-pass path cuts wall time by >40% vs the legacy two-pass baseline."""
    import time as _time

    media = tmp_path / "audio.webm"
    media.write_bytes(b"audio")
    info = {
        "extractor_key": "Youtube", "id": "8ccw0DznyRQ",
        "title": "Benchmark", "duration": 894, "live_status": "not_live",
    }

    # Scaled timings (1/50th of real runtime measurements: 1.7s startup,
    # 5 extraction requests, 2.0s playlist sleep, 1.2s media transfer).
    scale = 0.02
    startup_s = 1.7 * scale
    extract_reqs = 5
    transfer_s = 1.2 * scale

    def simulated_ytdlp(args, deadline):
        _time.sleep(startup_s)
        sleep_req = 0.0
        if "--sleep-requests" in args:
            sleep_req = float(args[args.index("--sleep-requests") + 1])
        if "--load-info-json" not in args:
            _time.sleep(extract_reqs * sleep_req * scale)
        if "--min-sleep-interval" in args:
            _time.sleep(2.0 * scale)
        if "--skip-download" not in args:
            _time.sleep(transfer_s)
        return subprocess.CompletedProcess(args, 0, _single_pass_stdout(info, media), "")

    # Legacy baseline: two invocations, --sleep-requests 1, --min-sleep-interval 1..3.
    t0 = _time.monotonic()
    simulated_ytdlp(["yt-dlp", "--sleep-requests", "1", "--skip-download"], None)
    simulated_ytdlp(["yt-dlp", "--min-sleep-interval", "1", "--load-info-json", "x"], None)
    legacy_elapsed = _time.monotonic() - t0

    monkeypatch.setattr(downloader, "_invoke_ytdlp", simulated_ytdlp)
    t1 = _time.monotonic()
    result = downloader.download_audio("https://www.youtube.com/watch?v=8ccw0DznyRQ", tmp_path)
    optimized_elapsed = _time.monotonic() - t1

    assert result.audio_path == media
    # Legacy ≈ (1.7 + 5.0 + 1.7 + 2.0 + 1.2) * 0.02 = 0.232s
    # Single-pass ≈ (1.7 + 2.5 + 1.2) * 0.02 = 0.108s (>50% reduction)
    assert optimized_elapsed < legacy_elapsed * 0.65


# --- 2026-12-02 failure-list fixes -----------------------------------------


def test_unsupported_url_gets_a_plain_typed_error(monkeypatch, tmp_path):
    from scribe.pipeline import downloader as d

    stderr = (
        "WARNING: [generic] Falling back on generic information extractor\n"
        "ERROR: Unsupported URL: https://example.com/article\n"
    )
    assert d.classify_ytdlp_failure(stderr) == d.REASON_UNSUPPORTED_URL
    monkeypatch.setattr(
        d, "_invoke_ytdlp", lambda args, deadline: subprocess.CompletedProcess(args, 1, "", stderr)
    )
    with pytest.raises(d.DownloadError) as exc:
        d.download_audio("https://example.com/article", tmp_path, timeout_seconds=0)
    assert exc.value.reason == d.REASON_UNSUPPORTED_URL
    assert "not point to a video or audio" in str(exc.value)
    assert "WARNING" not in str(exc.value)


def test_app_store_link_is_rejected_before_ytdlp(monkeypatch, tmp_path):
    from scribe.pipeline import downloader as d

    def boom(*_a, **_k):
        raise AssertionError("yt-dlp must not run for a known non-media host")

    monkeypatch.setattr(d, "_invoke_ytdlp", boom)
    with pytest.raises(d.DownloadError) as exc:
        d.download_audio("https://apps.apple.com/il/app/one-zero/id1554109300", tmp_path)
    assert exc.value.reason == d.REASON_UNSUPPORTED_URL
    assert "App Store" in str(exc.value)


def test_n_challenge_failure_is_classified_as_outdated_extractor():
    from scribe.pipeline import downloader as d

    stderr = (
        "WARNING: [youtube] R_HufH0Gfb4: n challenge solving failed: Some formats may be missing.\n"
        "WARNING: Only images are available for download. use --list-formats to see them\n"
        "ERROR: [youtube] R_HufH0Gfb4: Requested format is not available.\n"
    )
    assert d.classify_ytdlp_failure(stderr) == d.REASON_EXTRACTOR_OUTDATED


def test_base_args_suppress_the_update_nag():
    from scribe.pipeline import downloader as d

    assert "--no-update" in d._base_args("deno")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://vimeo.com/76979871", "https://player.vimeo.com/video/76979871"),
        ("https://www.vimeo.com/76979871/", "https://player.vimeo.com/video/76979871"),
        ("http://vimeo.com/76979871?share=copy", "https://player.vimeo.com/video/76979871"),
        ("https://vimeo.com/123456/abcdef0123", "https://player.vimeo.com/video/123456?h=abcdef0123"),
        ("https://vimeo.com/123456?h=abcdef0123", "https://player.vimeo.com/video/123456?h=abcdef0123"),
        ("https://vimeo.com/123456?share=copy&h=abc123#t=5", "https://player.vimeo.com/video/123456?h=abc123"),
        ("https://vimeo.com/123456?h=not-a-hash", "https://player.vimeo.com/video/123456"),
        ("https://player.vimeo.com/video/76979871", "https://player.vimeo.com/video/76979871"),
        ("https://vimeo.com/channels/staffpicks/76979871", "https://vimeo.com/channels/staffpicks/76979871"),
        ("https://vimeo.com/user12345", "https://vimeo.com/user12345"),
        ("https://www.youtube.com/watch?v=jNQXAC9IVRw", "https://www.youtube.com/watch?v=jNQXAC9IVRw"),
    ],
)
def test_ytdlp_input_url_rewrites_vimeo_pages_to_player(url, expected) -> None:
    assert downloader.ytdlp_input_url(url) == expected


def test_download_audio_fetches_vimeo_page_through_player_url(tmp_path, monkeypatch) -> None:
    media = tmp_path / "audio.mp4"
    media.write_text("audio", encoding="utf-8")
    seen: list[list[str]] = []

    def fake_run(args, **kwargs):
        seen.append(list(args))
        info = {"extractor_key": "Vimeo", "id": "76979871", "title": "player", "duration": 62}
        return subprocess.CompletedProcess(
            args, 0, stdout=_single_pass_stdout(info, media), stderr=""
        )

    monkeypatch.setattr(downloader, "_run_ytdlp", fake_run)

    result = downloader.download_audio("https://vimeo.com/76979871", tmp_path)

    assert [args[-1] for args in seen] == ["https://player.vimeo.com/video/76979871"]
    assert result.video_id == "vimeo:76979871"


# --- #527: transient retry telemetry -------------------------------------------------

from prometheus_client import REGISTRY  # noqa: E402

from scribe.obs import metrics as scribe_metrics  # noqa: E402


def _retry_sample(reason: str) -> float:
    return REGISTRY.get_sample_value(
        "scribe_download_transient_retries_total", {"reason": reason}
    ) or 0.0


def _run_sample(reason: str, outcome: str) -> float:
    return REGISTRY.get_sample_value(
        "scribe_download_transient_runs_total", {"reason": reason, "outcome": outcome}
    ) or 0.0


def _scripted_run(monkeypatch, stderrs: list[str | None]) -> dict:
    """Fake yt-dlp: each entry is a failing stderr, ``None`` means success.
    No subprocess, no network, no real sleep."""
    calls = {"n": 0}

    def fake_run(args, capture_output, text):
        step = stderrs[min(calls["n"], len(stderrs) - 1)]
        calls["n"] += 1
        if step is None:
            return subprocess.CompletedProcess(args, 0, stdout="ok\n", stderr="")
        return subprocess.CompletedProcess(args, 1, stdout="", stderr=step)

    monkeypatch.setattr(downloader.subprocess, "run", fake_run)
    monkeypatch.setattr(downloader.time, "sleep", lambda d: None)
    monkeypatch.setattr(downloader.random, "uniform", lambda a, b: 0.0)
    return calls


_BOTWALL = "Sign in to confirm you're not a bot"
_MEDIA_403 = "ERROR: unable to download video data: HTTP Error 403: Forbidden"


def test_transient_retry_metrics_registered_with_zero_series() -> None:
    """Both reasons and outcomes are exported before any retry, so a read-only
    /metrics check can tell "no retries" from "metric missing"."""
    body = scribe_metrics.export()[0].decode()
    for reason in (REASON_BOTWALL_TRANSIENT, REASON_MEDIA_403_TRANSIENT):
        assert f'scribe_download_transient_retries_total{{reason="{reason}"}}' in body
        for outcome in ("recovered", "failed"):
            assert (
                f'scribe_download_transient_runs_total{{outcome="{outcome}",reason="{reason}"}}'
                in body
            )


def test_transient_retry_metrics_count_recovered_botwall_run(monkeypatch) -> None:
    calls = _scripted_run(monkeypatch, [_BOTWALL, _BOTWALL, None])
    retries0 = _retry_sample(REASON_BOTWALL_TRANSIENT)
    rec0 = _run_sample(REASON_BOTWALL_TRANSIENT, "recovered")
    fail0 = _run_sample(REASON_BOTWALL_TRANSIENT, "failed")

    assert downloader._run_ytdlp(["yt-dlp", "x"]).returncode == 0

    assert calls["n"] == 3
    assert _retry_sample(REASON_BOTWALL_TRANSIENT) - retries0 == 2
    assert _run_sample(REASON_BOTWALL_TRANSIENT, "recovered") - rec0 == 1
    assert _run_sample(REASON_BOTWALL_TRANSIENT, "failed") - fail0 == 0


def test_transient_retry_metrics_count_recovered_media_403_run(monkeypatch) -> None:
    _scripted_run(monkeypatch, [_MEDIA_403, None])
    retries0 = _retry_sample(REASON_MEDIA_403_TRANSIENT)
    rec0 = _run_sample(REASON_MEDIA_403_TRANSIENT, "recovered")

    assert downloader._run_ytdlp(["yt-dlp", "x"]).returncode == 0

    assert _retry_sample(REASON_MEDIA_403_TRANSIENT) - retries0 == 1
    assert _run_sample(REASON_MEDIA_403_TRANSIENT, "recovered") - rec0 == 1


def test_transient_retry_metrics_count_exhausted_run_as_failed(monkeypatch) -> None:
    calls = _scripted_run(monkeypatch, [_BOTWALL])
    retries0 = _retry_sample(REASON_BOTWALL_TRANSIENT)
    fail0 = _run_sample(REASON_BOTWALL_TRANSIENT, "failed")
    rec0 = _run_sample(REASON_BOTWALL_TRANSIENT, "recovered")

    with pytest.raises(DownloadError) as exc_info:
        downloader._run_ytdlp(["yt-dlp", "x"])

    assert exc_info.value.reason == REASON_BOTWALL_TRANSIENT
    assert calls["n"] == downloader.MAX_TRIES
    assert _retry_sample(REASON_BOTWALL_TRANSIENT) - retries0 == downloader.MAX_TRIES - 1
    assert _run_sample(REASON_BOTWALL_TRANSIENT, "failed") - fail0 == 1
    assert _run_sample(REASON_BOTWALL_TRANSIENT, "recovered") - rec0 == 0


def test_transient_retry_metrics_untouched_without_retry(monkeypatch) -> None:
    """First-try success, a non-transient failure and transient_retries=False
    leave every transient series unchanged."""
    keys = [
        (r, o)
        for r in (REASON_BOTWALL_TRANSIENT, REASON_MEDIA_403_TRANSIENT)
        for o in ("recovered", "failed")
    ]
    before = {k: _run_sample(*k) for k in keys}
    before_retries = {r: _retry_sample(r) for r, _ in keys}

    _scripted_run(monkeypatch, [None])
    downloader._run_ytdlp(["yt-dlp", "x"])
    _scripted_run(monkeypatch, ["Private video"])
    with pytest.raises(DownloadError):
        downloader._run_ytdlp(["yt-dlp", "x"])
    _scripted_run(monkeypatch, [_BOTWALL])
    with pytest.raises(DownloadError):
        downloader._run_ytdlp(["yt-dlp", "x"], transient_retries=False)

    assert {k: _run_sample(*k) for k in keys} == before
    assert {r: _retry_sample(r) for r, _ in keys} == before_retries


def _downloader_records(caplog, msg: str) -> list:
    return [r for r in caplog.records if r.name == "scribe.downloader" and r.getMessage() == msg]


def test_transient_retry_logs_each_retry_and_recovered_run(monkeypatch, caplog) -> None:
    """#527: a recovered run is attributable from the log (URL, reason, attempts,
    seconds the retries added), not only from process-wide counters."""
    _scripted_run(monkeypatch, [_BOTWALL, _BOTWALL, None])
    url = "https://www.youtube.com/watch?v=aaaaaaaaaaa"
    caplog.set_level(logging.INFO, logger="scribe.downloader")

    assert downloader._run_ytdlp(["yt-dlp", url]).returncode == 0

    retries = _downloader_records(caplog, "download transient retry")
    assert [r.attempt for r in retries] == [1, 2]
    assert all(r.levelno == logging.WARNING for r in retries)
    assert all(r.url == url and r.reason == REASON_BOTWALL_TRANSIENT for r in retries)
    # Zero jitter: 8s then 16s.
    assert [r.backoff_seconds for r in retries] == [8.0, 16.0]
    assert all(r.attempt_seconds >= 0 for r in retries)
    (run,) = _downloader_records(caplog, "download transient run")
    assert run.levelno == logging.INFO
    assert (run.url, run.reason, run.outcome, run.attempts) == (
        url, REASON_BOTWALL_TRANSIENT, "recovered", 3,
    )
    assert run.backoff_seconds == 24.0
    assert 0 <= run.added_seconds <= run.total_seconds


def test_transient_retry_logs_exhausted_run_as_failed_warning(monkeypatch, caplog) -> None:
    _scripted_run(monkeypatch, [_MEDIA_403])
    caplog.set_level(logging.INFO, logger="scribe.downloader")

    with pytest.raises(DownloadError):
        downloader._run_ytdlp(["yt-dlp", "x"])

    assert len(_downloader_records(caplog, "download transient retry")) == downloader.MAX_TRIES - 1
    (run,) = _downloader_records(caplog, "download transient run")
    assert run.levelno == logging.WARNING
    assert (run.reason, run.outcome, run.attempts) == (
        REASON_MEDIA_403_TRANSIENT, "failed", downloader.MAX_TRIES,
    )


def test_transient_retry_logs_nothing_without_retry(monkeypatch, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="scribe.downloader")
    _scripted_run(monkeypatch, [None])
    downloader._run_ytdlp(["yt-dlp", "x"])
    _scripted_run(monkeypatch, ["Private video"])
    with pytest.raises(DownloadError):
        downloader._run_ytdlp(["yt-dlp", "x"])
    _scripted_run(monkeypatch, [_BOTWALL])
    with pytest.raises(DownloadError):
        downloader._run_ytdlp(["yt-dlp", "x"], transient_retries=False)

    assert [r for r in caplog.records if r.name == "scribe.downloader"] == []


def test_metrics_endpoint_exposes_transient_retry_counters(monkeypatch) -> None:
    """The real /metrics route (same process registry as the worker threads)
    serves the counters after a recovered run."""
    from fastapi.testclient import TestClient

    from scribe.api import routes as routes_module
    from scribe.main import app

    _scripted_run(monkeypatch, [_MEDIA_403, None])
    downloader._run_ytdlp(["yt-dlp", "x"])
    expected = _run_sample(REASON_MEDIA_403_TRANSIENT, "recovered")
    assert expected >= 1

    class _StubSession:
        def scalar(self, *_a, **_k):
            return 0

    monkeypatch.setattr(routes_module, "_recent_vast_spend_usd", lambda session, hours=24: 0.0)
    app.dependency_overrides[routes_module.get_session] = lambda: _StubSession()
    try:
        resp = TestClient(app, client=("127.0.0.1", 50000)).get("/metrics")
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)

    assert resp.status_code == 200
    line = (
        'scribe_download_transient_runs_total{outcome="recovered",'
        f'reason="{REASON_MEDIA_403_TRANSIENT}"}} {expected}'
    )
    assert line in resp.text
    assert 'scribe_download_transient_retries_total{reason="media_403_transient"}' in resp.text


def test_audio_format_selector_caps_bitrate_by_default(monkeypatch) -> None:
    """#527: the transcription download prefers a speech-sized audio stream."""
    monkeypatch.setattr(settings, "download_audio_max_abr_kbps", 96)
    assert downloader.audio_format_selector() == "ba[abr<=?96]/ba/18/best[height<=360]"
    assert downloader.audio_format_selector(64) == "ba[abr<=?64]/ba/18/best[height<=360]"


@pytest.mark.parametrize("cap", [0, -1])
def test_audio_format_selector_cap_disabled(monkeypatch, cap: int) -> None:
    monkeypatch.setattr(settings, "download_audio_max_abr_kbps", cap)
    assert downloader.audio_format_selector() == "ba/18/best[height<=360]"


def _pick(selector: str, formats: list[dict]) -> str:
    """Resolve `selector` with yt-dlp's own format-selection engine."""
    from yt_dlp import YoutubeDL

    full = [
        {"url": f"https://example.invalid/{fmt['format_id']}", "protocol": "https", **fmt}
        for fmt in formats
    ]
    with YoutubeDL({"quiet": True}) as ydl:
        picked = list(ydl.build_format_selector(selector)({"id": "x", "formats": full}))
    assert picked, selector
    return picked[0]["format_id"]


_YT_AUDIO = [
    {"format_id": "139", "ext": "m4a", "acodec": "mp4a.40.5", "vcodec": "none", "abr": 48.8},
    {"format_id": "249", "ext": "webm", "acodec": "opus", "vcodec": "none", "abr": 52.1},
    {"format_id": "250", "ext": "webm", "acodec": "opus", "vcodec": "none", "abr": 68.9},
    {"format_id": "140", "ext": "m4a", "acodec": "mp4a.40.2", "vcodec": "none", "abr": 129.5},
    {"format_id": "251", "ext": "webm", "acodec": "opus", "vcodec": "none", "abr": 134.0},
    {"format_id": "18", "ext": "mp4", "acodec": "mp4a.40.2", "vcodec": "avc1", "height": 360,
     "abr": 96.0, "vbr": 400.0},
]


def test_audio_format_selector_picks_speech_sized_youtube_stream() -> None:
    """With the default cap yt-dlp picks Opus ~70 kbps (250), not 251/140."""
    assert _pick(downloader.audio_format_selector(96), _YT_AUDIO) == "250"
    assert _pick(downloader.audio_format_selector(0), _YT_AUDIO) == "251"


@pytest.mark.parametrize("vertical", [False, True])
def test_audio_format_selector_prefers_itag_18_without_audio_only_streams(vertical: bool) -> None:
    """web_embedded serves muxed streams only; the small progressive 18 beats the HLS variants."""
    sizes = {"91": 144, "92": 240, "93": 360, "18": 360, "94": 480, "96": 1080}
    formats = [
        {
            "format_id": itag, "ext": "mp4", "acodec": "mp4a.40.2", "vcodec": "avc1",
            "height": short * 16 // 9 if vertical else short,
            "protocol": "https" if itag == "18" else "m3u8_native",
        }
        for itag, short in sizes.items()
    ]
    assert _pick(downloader.audio_format_selector(96), formats) == "18"


def test_audio_format_selector_falls_back_when_only_high_bitrate_audio() -> None:
    """A podcast host serving only a 192 kbps MP3 still downloads it."""
    formats = [{"format_id": "mp3", "ext": "mp3", "acodec": "mp3", "vcodec": "none", "abr": 192.0}]
    assert _pick(downloader.audio_format_selector(96), formats) == "mp3"


def test_audio_format_selector_keeps_unknown_bitrate_audio() -> None:
    """Formats without an `abr` still qualify (`<=?`), e.g. a bare direct-media URL."""
    formats = [{"format_id": "direct", "ext": "m4a", "acodec": "mp4a.40.2", "vcodec": "none"}]
    assert _pick(downloader.audio_format_selector(96), formats) == "direct"
