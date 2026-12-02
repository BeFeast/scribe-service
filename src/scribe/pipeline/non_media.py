"""Hosts that never serve a video or audio stream Scribe can transcribe.

A link to an app store listing (job 935, 2026-12-02: an ok-gobot share of
``apps.apple.com/...``) reached yt-dlp, fell through to the generic extractor
and failed as an opaque ``DownloadError ... Unsupported URL``. Rejecting such
hosts with a plain message at submit time keeps them out of the failure list;
the downloader applies the same check for jobs created by other paths.
"""
from __future__ import annotations

from urllib.parse import urlsplit

# host (or parent domain) -> human label used in the rejection message.
NON_MEDIA_HOSTS: dict[str, str] = {
    "apps.apple.com": "an App Store page",
    "itunes.apple.com": "an App Store page",
    "play.google.com": "a Google Play page",
    "chromewebstore.google.com": "a Chrome Web Store page",
    "chrome.google.com": "a Chrome Web Store page",
    "apps.microsoft.com": "a Microsoft Store page",
}


def non_media_reason(url: str) -> str | None:
    """Return a user-facing rejection message for a known non-media URL, else None."""
    try:
        host = (urlsplit(url.strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if host.startswith("www."):
        host = host[4:]
    label = NON_MEDIA_HOSTS.get(host)
    if label is None:
        return None
    return f"this link is {label}, not a video or audio — Scribe can only transcribe media links"
