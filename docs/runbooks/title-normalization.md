# Social caption titles

The downloader normalizes whitespace (including invisible direction marks) and
strips social decoration:

- pipe-delimited engagement counters in English, Russian and Hebrew UIs
  (`9.9K views · 61 reactions |`, `1,2 тыс. просмотров |`, `1.2 אלף צפיות |`);
- a trailing platform name (`| Facebook`, `| Instagram`, `| TikTok`, `| Threads`)
  and, in such Facebook-style titles, the `| By <page>` part before it;
- a trailing `| <author>` or `| By <author>` only when it matches the extracted
  author name, and an X-style `<author> - ` prefix under the same rule;
- the Instagram/Threads wrapper `<name> on Instagram: "<caption>"`;
- trailing links and trailing hashtag runs. A hashtag starts with a letter, so
  `Episode #3` and `Learn C#` stay, and a caption made only of hashtags stays.

Each step keeps a non-empty remainder; a bare URL title is left as it is. Titles longer than 120 characters after cleanup are
cut at a word boundary to at most 100 characters including the ellipsis. A single
overlong word falls back to a character cut.

`jobs.original_title` and `transcripts.original_title` retain the exact raw value
only when it differs from the display title. The nullable columns are added by
Alembic revision `j4k5l6m7n807`; the migration does not rewrite existing data.
The transcript detail API exposes `original_title`.

For long captions, worker completion and API resummarize reuse the first useful
Markdown heading in the existing summary, skipping frontmatter, code fences and
generic headings such as TL;DR, Summary and Кратко, plus the section names of
the summary prompts (Основная идея, Ключевые моменты, Выводы / Action Items,
Риски и ограничения) and their English/Hebrew equivalents. A heading joined
from generic parts with `/`, `&`, `and` or `и` is generic too. The heading is cleaned and
bounded to 120 characters. Without a useful heading, the truncated caption is
kept. There is no additional LLM call. The original caption preserves the
long-title decision across retries. Short titles are not replaced by headings.

Summary frontmatter `source` uses the resulting title as a Unicode-safe slug,
capped at 80 characters. Tag slug rules are unchanged. Library titles have a
three-line CSS clamp and full-text tooltips; detail titles wrap without a clamp.
Active job cards (desktop and mobile queue), the mobile share sheet and the
command palette use the same three-line `bounded-title` clamp. An operator
retry copies `original_title` to the new job.

## Existing rows

The backfill ships in the package as the `scribe-normalize-titles` command
(`scribe.db.title_backfill`), so it is available inside the container image;
`scripts/normalize_titles.py` is a thin wrapper for checkouts. After upgrading
the target database schema, run it with an explicit database URL. The default
is a dry-run: it prints one line per changed row, with old titles previewed to
80 characters, a category (`title`, `source link only`, `job/metadata only`,
`job without transcript`) and a summary count, then rolls back. `--apply`
commits. `--transcript-id N` (repeatable) limits the run to given transcripts
and skips jobs without a transcript. Repeated application is idempotent. The
command makes no network or LLM calls and leaves transcript bodies intact.

```bash
SCRIBE_DATABASE_URL='<target-database-url>' uv run scribe-normalize-titles
SCRIBE_DATABASE_URL='<target-database-url>' uv run scribe-normalize-titles --transcript-id 722
SCRIBE_DATABASE_URL='<target-database-url>' uv run scribe-normalize-titles --apply
```

A dry-run against a copy of production data is expected to report more rows
than the 0.24.0 run did: the wider rules also touch short titles that end in
hashtags or platform suffixes. Review the report before any `--apply`.

No production backfill is part of an implementation PR. Tests use the isolated
database selected by `SCRIBE_TEST_DATABASE_URL` and exercise dry-run, apply,
scoping, repeat application, migration upgrade/downgrade, and worker/API
write-back.
