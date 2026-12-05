"""Social metadata cleanup must preserve ordinary, multilingual titles."""
import pytest

from scribe.pipeline.titles import (
    MAX_SOURCE_SLUG_LENGTH,
    MAX_TITLE_LENGTH,
    TRUNCATED_TITLE_LENGTH,
    normalize_title,
    summary_heading,
    summary_source,
    title_slug,
)


@pytest.mark.parametrize("prefix", [
    "9.9K views · 61 reactions | ",
    "1M Views • 2.5K Likes | ",
    "1,234 views | ",
    "1 view · 1 reaction | ",
    "2.1B plays · 56 comments · 3 shares | ",
])
def test_engagement_prefix(prefix):
    assert normalize_title(prefix + "A useful title | Sergey Pimenov", author="Sergey Pimenov", platform="facebook") == (
        "A useful title", False,
    )


@pytest.mark.parametrize("title", [
    "A short title", "Notion как общая память для ИИ-агентов", "זיכרון משותף לסוכני בינה מלאכותית",
    "100 views of Jerusalem", "Tools | Unknown Author", "100 views | a study",
])
def test_short_titles(title):
    assert normalize_title(title) == (title, False)


def test_whitespace_and_known_author_only():
    assert normalize_title("  Hello\n\tworld | Jane Doe  ", author="jane   doe", platform="facebook") == ("Hello world", False)
    assert normalize_title("Hello | Jane Doe", author="Someone Else", platform="facebook") == ("Hello | Jane Doe", False)
    assert normalize_title("Hello | Jane Doe") == ("Hello | Jane Doe", False)


@pytest.mark.parametrize("word", ["caption", "кириллица", "עברית", "x" * 150])
def test_long_titles_are_bounded(word):
    raw = (word + " ") * 40
    title, was_long = normalize_title(raw)
    assert was_long
    assert len(title) <= TRUNCATED_TITLE_LENGTH
    assert title.endswith("…")
    assert normalize_title(title) == (title, False)
    if len(word) < TRUNCATED_TITLE_LENGTH:
        assert title.removesuffix("…").endswith(word)


def test_threshold_after_removing_metadata():
    assert normalize_title("9.9K views · 61 reactions | " + "a" * 120, platform="facebook") == ("a" * 120, False)
    assert normalize_title("a" * 121)[1]


@pytest.mark.parametrize("markdown,expected", [
    ('---\nsource: "[[huge]]"\n# fake heading\n---\n## **Notion** как общая память\n', "Notion как общая память"),
    ("## TL;DR\ntext\n## Summary\n## Кратко\n## A meaningful topic", "A meaningful topic"),
    ("```md\n# Fake\n```\n### [Shared memory](https://example.test) ###", "Shared memory"),
    ("~~~\n# Fake\n~~~\n# זיכרון משותף", "זיכרון משותף"),
    ("## Почему стоит учить C#", "Почему стоит учить C#"),
    ("## Learn F# fast ##", "Learn F# fast"),
    ("## Summary\nNo other heading", None),
    ("ordinary prose", None),
    (None, None),
])
def test_summary_heading(markdown, expected):
    assert summary_heading(markdown) == expected


def test_heading_is_bounded():
    assert len(summary_heading("## " + "topic " * 70)) <= MAX_TITLE_LENGTH


def test_source_is_bounded_unicode_and_body_is_preserved():
    title = "Память для агентов " * 60
    slug = title_slug(title)
    assert len(slug) <= MAX_SOURCE_SLUG_LENGTH
    assert slug.startswith("память-для-агентов")
    md = '---\nsource: "[[old]]"\ntags: [ai]\n---\n## Heading\nsource: [[body]]\n'
    result = summary_source(md, title)
    assert f'source: "[[{slug}]]"' in result
    assert result.endswith("## Heading\nsource: [[body]]\n")
    assert summary_source(result, title) == result
    assert summary_source("# No YAML", title) == "# No YAML"
    assert title_slug("!!!") == "transcript"


def test_summary_prompt_uses_a_bounded_source_slug():
    from scribe.pipeline.summarizer import _build_prompt

    raw = "Caption about AI agents " * 80
    for explicit_slug in (None, "overlong-slug-" * 100):
        _, instructions = _build_prompt(
            "transcript", title=raw, transcript_slug=explicit_slug, summary_date=None,
            prompt_version=None, prompt_body='source: "[[{transcript_slug}]]"',
        )
        slug = instructions.split("[[", 1)[1].split("]]", 1)[0]
        assert len(slug) <= MAX_SOURCE_SLUG_LENGTH
        assert slug == title_slug(explicit_slug or raw)


# --- #487 follow-up: platform decoration seen on Facebook, Instagram, X ---

@pytest.mark.parametrize("raw,author,platform,expected", [
    ("1,2 тыс. просмотров · 45 реакций | Подпись к ролику | Иван Петров", "Иван Петров", "facebook", "Подпись к ролику"),
    ("3 млн просмотров | Подпись", None, "facebook", "Подпись"),
    ("\u200f1.2 אלף צפיות · 45 תגובות | כיתוב קצר", None, "facebook", "כיתוב קצר"),
    ("Short caption | By Jane Doe | Facebook", None, "facebook", "Short caption"),
    ("Short caption | Facebook", None, "facebook", "Short caption"),
    ("Short caption | By Jane Doe", "Jane Doe", "facebook", "Short caption"),
    ('Jane Doe on Instagram: "Great caption here #ai #ml"', None, "instagram", "Great caption here"),
    ("Jane Doe в Instagram: «Подпись к посту»", None, "instagram", "Подпись к посту"),
    ("Jane Doe - Post text about things https://t.co/abc", "Jane Doe", "twitter", "Post text about things"),
    ("Caption text #ai #tech #shorts", None, "tiktok", "Caption text"),
    ("Caption | Facebook #topic #news", None, "facebook", "Caption"),
    ("Caption | By Jane Doe | Facebook https://example.com #topic #news", None, "facebook", "Caption"),
    ('Jane on Instagram: “Caption https://example.com” | Instagram', None, "instagram", "Caption"),
    ("Caption | X", None, "x", "Caption"),
    ("Caption | Threads", None, "threads", "Caption"),
])
def test_platform_decoration_is_removed(raw, author, platform, expected):
    title, was_long = normalize_title(raw, author=author, platform=platform)
    assert (title, was_long) == (expected, False)
    assert normalize_title(title, author=author, platform=platform) == (title, False)


@pytest.mark.parametrize("raw,author,platform,source_url", [
    ("How to run ads | Facebook", None, "youtube", None),
    ("100 просмотров | Как мы их набрали", None, None, "https://example.com/post"),
    ("100 צפיות | איך הגענו אליהן", None, None, None),
    ("Queen - Bohemian Rhapsody", "Queen", None, "https://youtu.be/abcdefghijk"),
    ('Jane on Instagram: "Why captions matter', None, "instagram", None),
    ('Jane on Instagram: «Why captions matter”', None, "instagram", None),
    ('Jane on Instagram: " "', None, "instagram", None),
    ('Jane on Instagram: "Why captions matter"', None, "youtube", None),
    ("What does #MeToo", None, "twitter", None),
    ("Caption | Facebook #topic", None, "facebook", None),
    ("Visit https://example.com", None, None, "https://facebook.com.example.com/post"),
    ("Song | By The Beatles", None, "facebook", None),
    ("Jane Doe - Post text", "Someone Else", "twitter", None),
    ("Episode #3", None, "tiktok", None),
    ("Learn C#", None, "tiktok", None),
    ("#ai #ml #tech", None, "tiktok", None),
    ("https://www.facebook.com/reel/123", None, "facebook", None),
    ("https://example.com https://example.com/2", None, "facebook", None),
    ("Facebook", None, "facebook", None),
    ("Views | from the top", None, "facebook", None),
])
def test_ordinary_titles_keep_their_text(raw, author, platform, source_url):
    title, was_long = normalize_title(raw, author=author, platform=platform, source_url=source_url)
    assert (title, was_long) == (raw, False)
    assert normalize_title(title, author=author, platform=platform, source_url=source_url) == (title, False)



def test_transcript_722_shape_is_bounded():
    caption = "Длинный пост о том, как ИИ-агенты делят общую память и контекст между задачами. " * 15
    raw = f"12 тыс. просмотров · 300 реакций | {caption}| Автор Канала | Facebook"
    title, was_long = normalize_title(raw, author="Автор Канала", source_url="https://m.facebook.com/reel/123")
    assert was_long and len(raw) > 1_000
    assert len(title) <= TRUNCATED_TITLE_LENGTH
    assert title.startswith("Длинный пост") and title.endswith("…")
    assert len(title_slug(title)) <= MAX_SOURCE_SLUG_LENGTH
    assert normalize_title(title, platform="facebook") == (title, False)


@pytest.mark.parametrize("markdown,expected", [
    ("## TL;DR\n## Основная идея\n## Ключевые моменты\n## Выводы / Action Items\n## Риски и ограничения", None),
    ("## Риски и ограничения / Action Items", None),
    ("## Риски и ограничения | Action Items & Summary and Context", None),
    ("## Риски и ограничения / AI agents and shared memory", "Риски и ограничения / AI agents and shared memory"),
    ("## <Тема на русском — краткая, ёмкая>\n## TL;DR", None),
    ("## Key Takeaways & Action Items\n## Notion and shared memory", "Notion and shared memory"),
    ("## Основная идея\n## Память и контекст агентов", "Память и контекст агентов"),
])
def test_prompt_section_headings_are_not_titles(markdown, expected):
    assert summary_heading(markdown) == expected
