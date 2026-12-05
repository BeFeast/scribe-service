"""Deterministic display titles and bounded summary source links (no I/O)."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

MAX_TITLE_LENGTH = 120
TRUNCATED_TITLE_LENGTH = 100
MAX_SOURCE_SLUG_LENGTH = 80

_SOCIAL_DOMAINS = {
    "facebook.com", "fb.watch", "fb.com", "instagram.com", "tiktok.com",
    "threads.net", "threads.com", "x.com", "twitter.com",
}
_SOCIAL_PLATFORMS = {"facebook", "instagram", "tiktok", "threads", "x", "twitter"}

# Counts as social platforms render them in English, Russian and Hebrew UIs,
# e.g. "9.9K views", "1,2 тыс. просмотров", "1.2 אלף צפיות".
_COUNT = r"\d[\d,.]*(?:\s?(?:[KMB]|тыс\.?|млн\.?|млрд\.?|אלף|מיליון))?"
_METRIC_WORDS = (
    r"views?|plays?|reactions?|likes?|comments?|shares?|reposts?"
    r"|просмотр(?:ов|а)?|реакци(?:й|и|я)|лайк(?:ов|а)?|комментари(?:ев|я|й)|репост(?:ов|а)?"
    r"|צפיות|צפייה|תגובות|תגובה|שיתופים|שיתוף|לייקים|הצגות"
)
_METRIC = rf"{_COUNT}\s+(?:{_METRIC_WORDS})"
# Require the pipe delimiter: a title about "100 views" is still a title.
_ENGAGEMENT_PREFIX = re.compile(rf"^(?:{_METRIC})(?:\s*[·•]\s*{_METRIC})*\s*\|\s*", re.I)
# Facebook og:title style "<caption> | By <page> | Facebook".
_PLATFORM_SUFFIX = re.compile(r"\s*\|\s*(?:Facebook|Instagram|TikTok|Threads|Twitter|X)\s*$", re.I)
_BY_SUFFIX = re.compile(r"\s*\|\s*(?:By|От)\s+([^|]+?)\s*$", re.I)
# Instagram/Threads 'Jane on Instagram: "caption"' and the Russian UI variant.
_POST_WRAPPER = re.compile(
    r'^[^:"“«]+?\s+(?:on|в)\s+(?:Instagram|Threads)\s*:\s*'
    r'(?P<opening>["“«])(?P<body>.*\S.*?)(?P<closing>["”»])$', re.I,
)
_POST_QUOTES = {'"': '"', '“': '”', '«': '»'}
_URL = r"https?://\S+"
# A hashtag starts with a letter, so "Episode #3" and "Learn C#" are kept.
_HASHTAG = r"#[^\W\d_][\w-]*"
_DECORATION_TOKEN = re.compile(rf"{_URL}|{_HASHTAG}", re.I)
_TRAILING_DECORATION = re.compile(rf"(?:\s+{_URL}|(?:\s+{_HASHTAG}){{2,}})$", re.I)
_INVISIBLE = re.compile(r"[\u200b\u200e\u200f\u2066-\u2069\ufeff]")
_FRONTMATTER = re.compile(r"\A\ufeff?\s*---\s*\n.*?\n(?:---|\.\.\.)\s*(?:\n|$)", re.S)
# Section names used by the summary prompts and common LLM output; they
# describe a part of the summary, not its subject.
_GENERIC_HEADINGS = {
    "tldr", "summary", "кратко", "краткое содержание", "краткое резюме", "резюме",
    "overview", "key points", "key takeaways", "основные выводы", "выводы",
    "conclusion", "conclusions", "transcript", "транскрипт", "סיכום",
    "основная идея", "ключевые моменты", "ключевые идеи", "action items",
    "риски и ограничения", "итоги", "итог", "заключение", "введение", "контекст",
    "main idea", "key ideas", "main points", "takeaways", "highlights",
    "background", "context", "introduction", "metadata", "notes",
    "תקציר", "נקודות מפתח", "מסקנות", "רעיון מרכזי",
}


def _cut(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    prefix = value[:limit - 1]
    if " " in prefix and value[limit - 1] != " ":
        prefix = prefix.rsplit(" ", 1)[0]
    return prefix.rstrip(" ,.;:|-–—") + "…"


def _same_name(value: str, author: str | None) -> bool:
    return bool(author) and value.casefold() == " ".join(author.split()).casefold()


def _is_social_source(platform: str | None, source_url: str | None) -> bool:
    extractor = (platform or "").strip().casefold().split(":", 1)[0]
    if extractor and extractor != "generic":
        return extractor in _SOCIAL_PLATFORMS or extractor.startswith("facebook")
    try:
        host = (urlsplit(source_url or "").hostname or "").rstrip(".")
    except ValueError:
        return False
    return any(host == domain or host.endswith(f".{domain}") for domain in _SOCIAL_DOMAINS)


def _clean_social_metadata(title: str, author: str | None) -> str:
    """Strip platform decoration; every step keeps a non-empty remainder."""
    def keep(candidate: str) -> None:
        nonlocal title
        candidate = candidate.strip()
        if candidate:
            title = candidate

    while True:
        before = title
        keep(_ENGAGEMENT_PREFIX.sub("", title))
        wrapped = _POST_WRAPPER.match(title)
        if wrapped and _POST_QUOTES[wrapped["opening"]] == wrapped["closing"]:
            keep(wrapped["body"])
            continue
        decoration = _TRAILING_DECORATION.search(title)
        if decoration:
            caption = title[:decoration.start()]
            if any(not _DECORATION_TOKEN.fullmatch(word) for word in caption.split()):
                keep(caption)
        platform_suffix = _PLATFORM_SUFFIX.search(title)
        keep(_PLATFORM_SUFFIX.sub("", title))
        by = _BY_SUFFIX.search(title)
        # "| By X" is dropped for any X only inside a Facebook-style title.
        if by and (platform_suffix or _same_name(by[1], author)):
            keep(title[:by.start()])
        body, sep, suffix = title.rpartition(" | ")
        if body and sep and _same_name(suffix, author):
            keep(body)
        # X/Twitter: "<display name> - <post text>".
        head, sep, rest = title.partition(" - ")
        if sep and _same_name(head, author):
            keep(rest)
        if title == before:
            return title


def normalize_title(
    raw: str, *, author: str | None = None, platform: str | None = None, source_url: str | None = None,
) -> tuple[str, bool]:
    """Return (display title, was too long after metadata cleanup).

    Strip decoration only for known social sources. The length flag describes
    the input, so repeat applications preserve the display title, not the flag.
    """
    title = " ".join(_INVISIBLE.sub("", raw).split()) or " ".join(raw.split())
    social = _is_social_source(platform, source_url)
    if social:
        title = _clean_social_metadata(title, author)
    was_long = len(title) > MAX_TITLE_LENGTH
    if was_long:
        title = _cut(title, TRUNCATED_TITLE_LENGTH)
        if social:
            title = _clean_social_metadata(title, author)
    return title, was_long


def _is_generic_heading(heading: str) -> bool:
    def key(text: str) -> str:
        return " ".join(re.sub(r"[^\w\s]", "", text).split())

    def generic_segment(segment: str) -> bool:
        if key(segment) in _GENERIC_HEADINGS:
            return True
        pieces = map(key, re.split(r"\s+(?:and|и)\s+", segment.strip()))
        return all(piece in _GENERIC_HEADINGS for piece in pieces if piece)

    return all(map(generic_segment, re.split(r"\s*[/|&]\s*", heading.casefold())))


def summary_heading(markdown: str | None) -> str | None:
    """First useful Markdown heading, excluding frontmatter and fenced code."""
    body = _FRONTMATTER.sub("", markdown or "", count=1)
    fence: str | None = None
    for line in body.splitlines():
        stripped = line.lstrip()
        marker = re.match(r"(`{3,}|~{3,})", stripped)
        if marker:
            if fence is None:
                fence = marker[1]
            elif stripped.startswith(fence[0] * len(fence)):
                fence = None
            continue
        if fence:
            continue
        match = re.match(r"^ {0,3}#{1,6}\s+(.+?)(?:\s+#+)?\s*$", line)
        if not match:
            continue
        heading = re.sub(r"!?\[([^\]]+)\]\([^)]*\)", r"\1", match[1])
        heading = re.sub(r"<[^>]+>", "", heading)
        heading = " ".join(re.sub(r"[*_`~]", "", heading).split()).strip()
        if heading and not _is_generic_heading(heading):
            return _cut(heading, MAX_TITLE_LENGTH)
    return None


def title_slug(title: str) -> str:
    """Unicode-safe filename stem with a hard bound, independent of tag slugs."""
    title, _ = normalize_title(title)
    slug = re.sub(r"[\W_]+", "-", title.casefold(), flags=re.UNICODE).strip("-")
    return slug[:MAX_SOURCE_SLUG_LENGTH].rstrip("-") or "transcript"


def summary_source(markdown: str | None, title: str) -> str | None:
    """Set source only inside YAML frontmatter; leave body wikilinks alone."""
    if not markdown:
        return markdown
    match = _FRONTMATTER.match(markdown)
    if not match:
        return markdown
    frontmatter = match[0]
    source = f'source: "[[{title_slug(title)}]]"'
    if re.search(r"^source\s*:", frontmatter, flags=re.M):
        frontmatter = re.sub(r"^source\s*:.*$", lambda _: source, frontmatter, flags=re.M)
    else:
        frontmatter = frontmatter.replace("\n", f"\n{source}\n", 1)
    return frontmatter + markdown[match.end():]
