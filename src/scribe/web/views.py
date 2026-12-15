"""Web-UI: SPA shell plus legacy transcript browsing.

GET /                       -> React SPA shell
GET /queue, /history, /ops, /settings -> React SPA shell deep links
GET /classic                -> legacy transcript list (optional ?q=, ?tag=)
GET /feed.xml               -> RSS 2.0 of the latest transcripts

Both legacy views require the same authenticated actor as the JSON API
(verified Clerk JWT, extension token, machine bearer or trusted LAN) and only
ever list the actor's own transcripts.

Transcript detail lives in the SPA; /transcripts/{id} is handled by the API
router as JSON for clients or a browser redirect to #/transcript/{id}.
"""
from __future__ import annotations

import datetime as dt
import email.utils
import functools
import html
import json
import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import any_, or_, select
from sqlalchemy.orm import Session

from scribe.api.auth import Actor, default_owner
from scribe.api.routes import get_session, require_actor
from scribe.config import settings
from scribe.db.models import Transcript
from scribe.db.query import escape_like

router = APIRouter(tags=["web"])
_WEB_DIR = Path(__file__).parent
_TEMPLATES = Jinja2Templates(directory=str(_WEB_DIR / "templates"))
_SPA_STATIC_DIR = _WEB_DIR / "static" / "spa"
_SPA_MANIFEST_PATH = _SPA_STATIC_DIR / ".vite" / "manifest.json"
_BRAND_DIR = _WEB_DIR / "static" / "brand"
# Privacy policy / terms bodies live as HTML fragments so the text can be edited
# without touching Python. Google's OAuth consent screen requires both to be
# publicly reachable on the app's own domain before an app can be published.
_LEGAL_DIR = _WEB_DIR / "legal"
_LEGAL_PAGES = {
    "privacy": ("Privacy", "privacy.html"),
    "terms": ("Terms of Service", "terms.html"),
}
_LEGAL_UPDATED = "21 August 2026"
# Hard cap on the rows the home page renders. Keeps the page fast even after
# years of accretion; older entries are still reachable by tag/search.
_LIST_LIMIT = 200
_FEED_LIMIT = 40
_BRAND_CACHE = "public, max-age=86400"
# Owner-scoped listings must never be stored by a shared cache.
_PRIVATE_HEADERS = {"Cache-Control": "private, no-store", "Vary": "Authorization"}
_BRAND_ASSETS: dict[str, tuple[str, str]] = {
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
    "/favicon.svg": ("scribe.svg", "image/svg+xml"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/icon-maskable-512.png": ("icon-maskable-512.png", "image/png"),
}


@functools.cache
def _spa_asset_urls() -> dict[str, list[str]]:
    try:
        manifest = json.loads(_SPA_MANIFEST_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        manifest = {}

    entry = manifest.get("index.html")
    if entry is None:
        entry = next((item for item in manifest.values() if item.get("isEntry")), {})

    scripts = []
    if file := entry.get("file"):
        scripts.append(f"/static/spa/{file}")

    styles = [f"/static/spa/{path}" for path in entry.get("css", [])]
    return {"scripts": scripts, "styles": styles}


def _strip_frontmatter(text: str) -> str:
    """Drop a leading YAML frontmatter block so it doesn't render as a table."""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4 :].lstrip("\n")
    return text


def _build_filter(stmt, *, q: str | None, tag: str | None):
    """Apply optional search + tag filters in-place. q matches title +
    transcript_md case-insensitively; tag is exact-match against the
    Postgres array column."""
    if q:
        like = f"%{escape_like(q.strip())}%"
        stmt = stmt.where(or_(
            Transcript.title.ilike(like),
            Transcript.original_title.ilike(like),
            Transcript.transcript_md.ilike(like),
        ))
    if tag:
        # Postgres-specific: `value = ANY(array_col)`. tags column is TEXT[].
        stmt = stmt.where(tag.strip() == any_(Transcript.tags))
    # Always hide partials from the home/RSS view; the include_partial JSON
    # query param is the API-side opt-in for ops.
    stmt = stmt.where(Transcript.summary_md.is_not(None))
    return stmt


@router.get("/", response_class=HTMLResponse)
@router.get("/queue", response_class=HTMLResponse)
@router.get("/history", response_class=HTMLResponse)
@router.get("/ops", response_class=HTMLResponse)
@router.get("/settings", response_class=HTMLResponse)
@router.get("/__spa__/", response_class=HTMLResponse)
@router.get("/__spa__/{spa_path:path}", response_class=HTMLResponse)
def spa_shell(request: Request, spa_path: str = "") -> HTMLResponse:
    assets = _spa_asset_urls()
    return _TEMPLATES.TemplateResponse(
        request,
        "spa.html",
        {"scripts": assets["scripts"], "styles": assets["styles"]},
    )


@router.get("/about", response_class=HTMLResponse)
def about_page(request: Request) -> HTMLResponse:
    """Plain server-rendered product page: no scripts, absolute policy links.

    This is the URL to give to automated reviewers (Google OAuth brand
    verification points its "Application home page" here): the SPA shell is
    JS-painted and login-gated, which such checkers repeatedly failed."""
    return _TEMPLATES.TemplateResponse(request, "about.html", {})


@router.get("/robots.txt", include_in_schema=False)
def robots_txt() -> Response:
    # Explicit allow-all so crawler-facing behaviour is ours, not inferred.
    return Response("User-agent: *\nAllow: /\n", media_type="text/plain")


@router.get("/privacy", response_class=HTMLResponse)
def privacy_page(request: Request) -> HTMLResponse:
    return _legal_page(request, "privacy")


@router.get("/terms", response_class=HTMLResponse)
def terms_page(request: Request) -> HTMLResponse:
    return _legal_page(request, "terms")


def _legal_page(request: Request, key: str) -> HTMLResponse:
    title, filename = _LEGAL_PAGES[key]
    return _TEMPLATES.TemplateResponse(
        request,
        "legal.html",
        {
            "page_title": title,
            "updated": _LEGAL_UPDATED,
            "body": (_LEGAL_DIR / filename).read_text(encoding="utf-8"),
        },
    )


def _brand_response(filename: str, media_type: str) -> Response:
    return FileResponse(
        _BRAND_DIR / filename,
        media_type=media_type,
        headers={"Cache-Control": _BRAND_CACHE},
    )


@router.get("/favicon.ico", include_in_schema=False)
def favicon_ico() -> Response:
    return _brand_response(*_BRAND_ASSETS["/favicon.ico"])


@router.get("/favicon.svg", include_in_schema=False)
def favicon_svg() -> Response:
    return _brand_response(*_BRAND_ASSETS["/favicon.svg"])


@router.get("/apple-touch-icon.png", include_in_schema=False)
def apple_touch_icon() -> Response:
    return _brand_response(*_BRAND_ASSETS["/apple-touch-icon.png"])


@router.get("/icon-192.png", include_in_schema=False)
def icon_192() -> Response:
    return _brand_response(*_BRAND_ASSETS["/icon-192.png"])


@router.get("/icon-512.png", include_in_schema=False)
def icon_512() -> Response:
    return _brand_response(*_BRAND_ASSETS["/icon-512.png"])


@router.get("/icon-maskable-512.png", include_in_schema=False)
def icon_maskable_512() -> Response:
    return _brand_response(*_BRAND_ASSETS["/icon-maskable-512.png"])


@router.get("/manifest.webmanifest", include_in_schema=False)
def webmanifest() -> Response:
    body = json.dumps(
        {
            "name": "Scribe",
            "short_name": "Scribe",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#f5f6f9",
            "theme_color": "#657153",
            "icons": [
                {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                {
                    "src": "/icon-maskable-512.png",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "maskable",
                },
            ],
        }
    )
    return Response(
        body,
        media_type="application/manifest+json",
        headers={"Cache-Control": _BRAND_CACHE},
    )


@router.get("/classic", response_class=HTMLResponse)
def classic_index(
    request: Request,
    session: Session = Depends(get_session),
    q: str | None = Query(None, description="Substring against title + transcript_md"),
    tag: str | None = Query(None, description="Exact tag match"),
    actor: Actor = Depends(require_actor),
) -> HTMLResponse:
    stmt = _build_filter(select(Transcript), q=q, tag=tag).order_by(Transcript.id.desc()).limit(_LIST_LIMIT)
    rows = session.scalars(_scope_to_actor(stmt, actor)).all()
    return _TEMPLATES.TemplateResponse(
        request,
        "list.html",
        {"transcripts": rows, "q": q or "", "tag": tag or ""},
        headers=_PRIVATE_HEADERS,
    )


def _scope_to_actor(stmt, actor: Actor):
    """Restrict a Transcript query to what ``actor`` owns.

    Trusted-LAN and machine-bearer callers are not a person; they keep the
    pre-auth behaviour of seeing the configured default owner's transcripts
    (everything when no default owner is configured). Every other actor,
    admins included, only sees its own transcripts: these views are personal
    listings, not an admin console.
    """
    if actor.is_trusted_lan or actor.kind == "machine":
        owner = default_owner()
        if owner is None:
            return stmt
        return stmt.where(Transcript.owner_subject == owner.subject)
    if actor.owner_id is not None:
        if actor.subject is not None:
            return stmt.where(
                or_(Transcript.owner_id == actor.owner_id, Transcript.owner_subject == actor.subject)
            )
        return stmt.where(Transcript.owner_id == actor.owner_id)
    if actor.subject is not None:
        return stmt.where(Transcript.owner_subject == actor.subject)
    raise HTTPException(status_code=403, detail="owner-scoped access requires a user account")


# ---------------------------------------------------------------- RSS feed
def _summary_excerpt(transcript: Transcript, limit: int = 320) -> str:
    """First N chars of the summary body, with frontmatter stripped and
    markdown reduced to plain text suitable for a feed reader."""
    body = _strip_frontmatter(transcript.summary_md or "")
    # quickly strip markdown headings + emphasis + lists for the excerpt
    body = re.sub(r"^#+\s*", "", body, flags=re.MULTILINE)
    body = re.sub(r"[*_`]+", "", body)
    body = re.sub(r"\s+", " ", body).strip()
    return body[:limit] + ("…" if len(body) > limit else "")


def _rss_date(when: dt.datetime) -> str:
    # RFC 822 — RSS spec. email.utils.formatdate is locale-independent;
    # strftime would honour LC_TIME and emit non-English month/day names
    # on hosts that aren't on C / en_US, breaking strict feed parsers.
    return email.utils.formatdate(when.astimezone(dt.UTC).timestamp(), usegmt=True)


@router.get("/feed.xml", include_in_schema=False)
def feed(
    request: Request,
    session: Session = Depends(get_session),
    tag: str | None = Query(None, description="Optional tag filter"),
    actor: Actor = Depends(require_actor),
) -> Response:
    stmt = _build_filter(select(Transcript), q=None, tag=tag).order_by(Transcript.id.desc()).limit(_FEED_LIMIT)
    rows = session.scalars(_scope_to_actor(stmt, actor)).all()
    base = html.escape(settings.public_base_url.rstrip("/"))
    title_suffix = f" — tag:{tag}" if tag else ""
    items: list[str] = []
    for t in rows:
        link = f"{base}/transcripts/{t.id}"
        item_pub = _rss_date(t.created_at)
        item_title = html.escape(t.title or "Untitled")
        item_desc = html.escape(_summary_excerpt(t))
        cats = ""
        for raw_tag in (t.tags or []):
            cats += f"\n      <category>{html.escape(raw_tag)}</category>"
        items.append(
            f"    <item>\n"
            f"      <title>{item_title}</title>\n"
            f"      <link>{link}</link>\n"
            f"      <guid isPermaLink=\"true\">{link}</guid>\n"
            f"      <description>{item_desc}</description>\n"
            f"      <pubDate>{item_pub}</pubDate>{cats}\n"
            f"    </item>"
        )
    now = _rss_date(dt.datetime.now(dt.UTC))
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        f"    <title>scribe{html.escape(title_suffix)}</title>\n"
        f"    <link>{base}/</link>\n"
        "    <description>Latest transcripts</description>\n"
        f"    <lastBuildDate>{now}</lastBuildDate>\n"
        + "\n".join(items)
        + "\n  </channel>\n</rss>\n"
    )
    return Response(
        content=body,
        media_type="application/rss+xml; charset=utf-8",
        headers=_PRIVATE_HEADERS,
    )
