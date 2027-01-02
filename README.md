# scribe-service

Self-hosted YouTube video-summary service. Submit a URL, get back a transcript +
a Markdown summary, browse history through an HTTP API or a server-rendered web
UI. Designed to be **delivery-agnostic** — consumers (a Telegram bot, an Obsidian
plugin, a CLI) handle whatever happens with the result.

[Forgejo](https://git.oklabs.uk/BeFeast/scribe-service) is canonical for issues,
PRs, CI, and releases. GitHub is a one-way publication; its issues and PRs are not monitored.

```
┌─────────┐  POST /jobs   ┌──────────┐
│ client  │ ─────────────▶│  scribe  │
└─────────┘  GET /jobs/id └─────┬────┘
                                │
            yt-dlp (residential IP) ─┐
            ffmpeg 16k mono ─────────┤
            Vast.ai whisper (GPU)  ──┼─▶ Postgres
            codex CLI summary  ──────┤
            Chhoto shortlinks  ──────┘
```

The original problem: `yt-dlp` on Vast.ai datacenter IPs trips YouTube's
intermittent bot-wall (`Sign in to confirm you're not a bot`). The bot-wall
is per-IP + per-client + at the `player` stage upstream of where PO tokens
apply — structurally unfixable without a residential IP. scribe runs the
download from a residential IP (a homelab box behind a regular ISP) and
keeps Vast.ai purely for whisper GPU transcription.

## Pipeline

| Stage | Where | Notes |
|---|---|---|
| Download | scribe host (LAN/residential) | yt-dlp + EJS via deno + client-fallback chain + bot-wall retry |
| Normalise audio | scribe host | ffmpeg → 16 kHz mono WAV |
| Transcribe | provider chain (`SCRIBE_TRANSCRIBE_PROVIDERS`) | In order, each failure falls through to the next: `elevenlabs` (Speech-to-Text API, word timings + speakers, monthly credit cap and account reserve), `groq` (hosted whisper-large-v3-turbo), `vast` (Vast.ai GPU `faster-whisper large-v3-turbo`, see `docker/vast/`). Every provider stores timed segments; `transcript.md` carries `[HH:MM:SS]` paragraphs (`Speaker N:` with several speakers). Default chain is `vast` only. |
| Summarise | scribe host | codex CLI (ChatGPT subscription) with versioned prompt templates |
| Shortlinks | scribe host → Chhoto | Public `go.oklabs.uk/<slug>` for both summary + transcript |
| Persist | Postgres | `Job` (queue) + `Transcript` (results) tables |

## Repo layout

```
src/scribe/
├── api/         routes.py, schemas.py     ─ FastAPI routes
├── db/          models.py, session.py     ─ SQLAlchemy 2.0
├── pipeline/    downloader, ffmpeg, whisper_client, summarizer, shortlinks
├── web/         views.py, templates/      ─ Jinja list + detail
├── worker/      loop.py                   ─ Postgres-backed queue worker (FOR UPDATE SKIP LOCKED)
├── prompts/     transcript-summary.v*.md  ─ versioned summariser prompts
├── config.py    pydantic-settings
└── main.py      FastAPI app + lifespan-started worker threads

docker/
└── vast/        Dockerfile + README       ─ whisper-only GPU image

migrations/      alembic                   ─ schema migrations
Dockerfile       service container
compose.yaml     reference deployment (env_file: .env, codex bind-mount, named-volume tmp)
```

## Quick start

```bash
# 1. Postgres + .env (DATABASE_URL, VAST_API_KEY, SHORTLINK_* env vars, ...)
cp .env.example .env  # edit values
docker compose up -d --build

# 2. Submit a job
curl -X POST http://localhost:13120/jobs \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://youtu.be/jNQXAC9IVRw","source":"manual"}'

# 3. Poll until done
curl http://localhost:13120/jobs/1
```

The service image runs `uv run alembic upgrade head` in its entrypoint before
starting Uvicorn. If migrations fail, the container exits instead of serving
traffic against a stale schema.

## Operational logs

The `scribe` compose service writes container stdout/stderr to journald with
the Docker tag `scribe`, so logs survive `docker compose up --build scribe`
replacing the container. To inspect logs from before the most recent redeploy
on the devbox:

```bash
journalctl --since "7 days ago" CONTAINER_TAG=scribe
```

Narrow the time window when investigating an incident, for example:

```bash
journalctl --since "2026-05-24 00:00" --until "2026-05-27 12:00" CONTAINER_TAG=scribe
```

Retention check on the devbox, verified 2026-05-27: journald uses persistent
storage under `/var/log/journal`, the visible journal spans 2026-04-23 through
2026-05-27, and journal disk usage is about 425 MB on a 129 GB root filesystem.
That is more than seven days of local journal capacity for scribe output.

## HTTP API (excerpt)

| Method | Path | Description |
|---|---|---|
| `POST` | `/jobs` | Submit a URL. Body: `{url, source?}`. Dedups by `video_id` against completed transcripts + in-flight jobs. |
| `GET` | `/jobs/quote?url=…&duration_seconds=…` | Before a submission: the job this Scribe already has for the video, and the estimated price of its length |
| `GET` | `/jobs/{id}` | Job status + embedded transcript when done |
| `GET` | `/transcripts` | List, paginated |
| `GET` | `/transcripts/{id}/summary.md` | Raw summary Markdown |
| `GET` | `/transcripts/{id}/transcript.md` | Raw transcript Markdown |
| `GET` | `/transcripts/{id}/segments.json` | Timed segments `{start, end, text, speaker?}` in seconds; optional `?include=words` adds `words` per segment when stored; `404` for rows without timings |
| `GET` | `/api/prompts` | List summarizer prompt versions and the active version |
| `GET` | `/api/prompts/{version}` | Raw prompt Markdown for `v1`, `v2`, or `v3` |
| `POST` | `/api/prompts/{version}` | Atomically replace a prompt version body |
| `POST` | `/api/prompts/active` | Switch the active prompt version |
| `POST` | `/api/prompts/dry-run` | Re-summarize an existing transcript with a chosen prompt without persisting |
| `POST` | `/api/transcripts/{id}/share-links` | Create a revocable share link. Body: `{target_kind, expires_at?, label?, recipient_note?}`; `target_kind` is `page`, `summary_markdown`, `transcript_markdown` or `ai_transcript`. Owner or admin only. |
| `GET` | `/api/transcripts/{id}/share-links` | List the transcript's share links, with `access_count` and `last_accessed_at` |
| `POST` | `/api/share-links/{id}/revoke` | Revoke a share link; its URL answers `410` from then on |
| `GET`, `HEAD` | `/share/{token}[.md\|.txt][?part=N]` | Public, no login. Suffixes and `?part` apply to `ai_transcript` links only |
| `GET` | `/feed.xml[?tag=]` | RSS 2.0 of the caller's latest transcripts. Requires auth like the JSON API |
| `GET` | `/classic[?q=&tag=]` | Legacy HTML transcript list of the caller. Requires auth like the JSON API |
| `GET` | `/healthz` | Liveness |

Web UI: `GET /` lists transcripts, `GET /transcripts/{id}` renders summary +
transcript as HTML.

### Copy for AI / agent access

An `ai_transcript` share link serves the raw transcript to a web AI (ChatGPT,
Claude, Gemini) or an agent, without a login and without a summary: it also
works for partial transcripts (`summary_md IS NULL`). The Share sheet's
"Copy for AI" action creates one with a 7-day, 30-day (default) or no expiry
and lists the active links with a Revoke button.

- **Format:** `Key: value` header lines (`Title`, `Source`, `Author`,
  `Platform`, `Duration`, `Language`, `Transcribed`, `Length`, `Timestamps`,
  `Note`; empty fields are left out), an empty line, `---`, an empty line, then
  the transcript text. The stored `## Metadata` block is not served. The raw
  source URL of an upload is never printed (`Source: uploaded file`), and
  neither is a Telegram private-chat URL.
- **Content type:** `/share/{token}` and `/share/{token}.txt` return
  `text/plain; charset=utf-8`; `/share/{token}.md` returns
  `text/markdown; charset=utf-8`. The body is the same. `HEAD` is answered too.
- **Headers on every `/share/*` response, errors included:**
  `X-Robots-Tag: noindex, nofollow, noarchive`, `Cache-Control: no-store`,
  `Access-Control-Allow-Origin: *` (no credentials),
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`.
  `robots.txt` does not block `/share/`, because user-initiated AI fetchers
  honour it.
- **Long transcripts:** the full text is always served without `?part`. Above
  100,000 characters the header adds `Parts available: M` and one URL per part;
  `?part=N` (1-based) serves a chunk of at most 100,000 characters, cut at a
  sentence end or whitespace, with `Part: N of M` and the next part's URL.
  An out-of-range part returns `404`.
- **Status codes:** unknown token `404`, revoked or expired `410`, suffix on a
  non-AI link `404`. Each successful `GET` increments `access_count` and sets
  `last_accessed_at`.

An agent with the machine bearer token creates a link and fetches it like this
(`share_url_md` is `share_url` plus `.md`):

```bash
curl -s -X POST https://scribe.example/api/transcripts/123/share-links \
  -H "Authorization: Bearer $SCRIBE_MACHINE_TOKEN" -H "Content-Type: application/json" \
  -d '{"target_kind":"ai_transcript","expires_at":"2026-12-31T00:00:00Z","label":"agent:my-bot"}' | jq -r .share_url_md
curl -s "https://scribe.example/share/<token>.md"          # full text
curl -s "https://scribe.example/share/<token>.md?part=2"   # chunk N for long transcripts
```

## Production acceptance

Run from Scribe's trusted LAN with Bun, Node.js and an existing Chrome DevTools
Protocol (CDP) endpoint. Set `SCRIBE_VERIFY_CDP_URL` to the endpoint's HTTP
origin. Production must have the acceptance job API and its schema migration
deployed. Then run:

```bash
bun install --cwd scripts --frozen-lockfile
scripts/verify all
```

Run `scripts/verify <scenario>` for one scenario from `acceptance/`.
`copy-for-ai-share` creates its own fixture when run on its own and reuses the
same transcription during `all`. The extension scenario reports `MANUAL` with
the setup it needs. Automated runs submit an isolated production job. Cleanup
verifies ownership of its transcript and share before deleting them. The runner
prints the directory containing screenshots and `result.json`.
Set `TMPDIR` to choose where `mktemp` creates that directory.

## Auth v2

Scribe keeps product authorization in Postgres. Clerk signs humans in; Scribe
verifies Clerk JWTs with the configured JWKS, maps the Clerk subject/email to a
local `users` row, and scopes jobs/transcripts by `owner_id`.
If the Clerk session token does not include an email claim, Scribe uses the
Clerk Backend API and `SCRIBE_CLERK_SECRET_KEY` to resolve the user profile by
Clerk subject. After a subject is linked to a local user, future session tokens
do not need to carry email on every request.

Configure:

```bash
SCRIBE_AUTH_CLERK_ISSUER=https://your-clerk-domain
SCRIBE_AUTH_CLERK_JWKS_URL=https://your-clerk-domain/.well-known/jwks.json
SCRIBE_CLERK_BACKEND_API_URL=https://api.clerk.com
SCRIBE_CLERK_SECRET_KEY=...
SCRIBE_BOOTSTRAP_ADMIN_EMAIL=admin@example.com
SCRIBE_MACHINE_BEARER_TOKEN=... # automation fallback only
```

The bootstrap admin email is only used when the first Clerk user signs in and
the `users` table is empty. After that, admins manage allowed users through:

```bash
curl -H "Authorization: Bearer <admin Clerk session token>" \
  -X POST http://localhost:13120/api/admin/users \
  -H "Content-Type: application/json" \
  -d '{"email":"user@example.com","role":"user"}'
```

Trusted LAN clients remain passwordless. External clients must use a Clerk
session token, a generated extension token, or the machine bearer token. To set
up the Chrome extension without fishing secrets from Infisical, sign in to the
Scribe UI, create an extension token with:

```bash
curl -H "Authorization: Bearer <admin Clerk session token>" \
  -X POST http://localhost:13120/api/auth/extension-token \
  -H "Content-Type: application/json" \
  -d '{"label":"Chrome extension"}'
```

Only a verified Clerk user session can mint a token. On the trusted LAN the UI
works without signing in; Settings offers an optional Clerk sign-in, and only
the token request carries the Clerk session (other LAN requests keep the
trusted-LAN identity). Trusted-LAN, machine-bearer and extension-token callers
get `403`.

Store the returned `stx_...` token in the extension and send it as
`Authorization: Bearer stx_...` on `POST /jobs`. The raw public transcript and
summary links under `/transcripts/{id}` remain public.

`/feed.xml` and `/classic` accept the same credentials as the JSON API and list
only the caller's own transcripts. Trusted LAN and machine-bearer callers see
the default owner's transcripts. Anonymous external requests get `401`. RSS
readers cannot send a Clerk session token, so outside the trusted LAN the feed
works only for clients that can send `Authorization: Bearer` (machine bearer or
extension token); there is no feed token in the URL yet.

### Trusted LAN behind a reverse proxy or tunnel

"Trusted LAN" means the client address is inside `SCRIBE_TRUSTED_CIDRS`
(default: loopback only). Which address counts as the client depends on
`SCRIBE_TRUSTED_PROXIES`:

- **Unset (default).** `X-Forwarded-For` is never read; the TCP peer is the
  client. A request whose TCP peer sends `X-Forwarded-For` is not treated as
  trusted LAN: that peer is a proxy nobody declared, and the real client is
  unknown.
- **Set** (comma-separated CIDRs/IPs of your proxies). A request carrying
  `X-Forwarded-For` counts only when its TCP peer is one of them; from any
  other peer it is not trusted LAN. The chain is read right-to-left,
  skipping declared proxies, so a client cannot spoof the leftmost entry.
  All `X-Forwarded-For` header lines are read, in order. The client stays
  unresolved, and is never trusted, when the chain has an empty or non-IP
  entry (a port, `unknown`, an obfuscated identifier, an IPv6 zone id),
  when a declared proxy sends no `X-Forwarded-For`, or when the chain holds
  only declared proxies.

The image starts uvicorn with `--no-proxy-headers`, so only scribe reads
`X-Forwarded-For`. If you launch uvicorn yourself behind a proxy, pass the
same flag. The same applies to `X-Forwarded-Proto`: scribe honours it (only
`http`/`https`, the rightmost value) only from a declared proxy, and only to
pick the scheme of share links when `SCRIBE_PUBLIC_BASE_URL` is still the
localhost default. The last declared proxy (scribe's TCP peer) must set
`X-Forwarded-Proto` itself, overwriting any value a client sent. **In production, set `SCRIBE_PUBLIC_BASE_URL` explicitly**
to the public `https://` origin; share links then never depend on request
headers.

**What scribe can and cannot detect.** It sees only the TCP peer and the
`X-Forwarded-For` chain it receives. The undeclared-proxy check applies to
the immediate peer, and only when `X-Forwarded-For` is present. scribe
cannot tell that a request was proxied in these cases:

- a proxy that strips or does not send `X-Forwarded-For` looks like a
  direct client at the proxy's own address;
- an undeclared proxy further up the chain whose address is inside
  `SCRIBE_TRUSTED_CIDRS` looks like a trusted LAN client to the declared
  proxy below it.

Either case grants trusted-LAN access to everything that proxy forwards.
Behind any reverse proxy or tunnel (nginx, Caddy, Traefik, a
Cloudflare/ngrok-style tunnel, a container ingress), the whole chain is
therefore the operator's responsibility:

- `SCRIBE_TRUSTED_PROXIES` is **required** and must list **every** hop that
  forwards client traffic to scribe, not only the last one;
- every hop must append to `X-Forwarded-For`, never strip or overwrite it;
- `SCRIBE_TRUSTED_CIDRS` must not contain the address of any proxy or
  tunnel that accepts traffic from the internet.

At startup scribe logs a warning when `SCRIBE_TRUSTED_CIDRS` is customised but
`SCRIBE_TRUSTED_PROXIES` is empty.

## Secret delivery (Infisical Agent sidecar)

`scribe` reads its boot-time secrets (`SCRIBE_TRUSTED_CIDRS`,
`SCRIBE_MACHINE_BEARER_TOKEN`, etc.) from env vars rendered into a
shared volume by an Infisical Agent sidecar. The container entrypoint
sources `/secrets/scribe.env` before launching uvicorn, and refuses to
start if those required secrets are missing — this prevents the boot-
time race that previously left scribe serving with the loopback-only
`trusted_cidrs` default and 401-ing every LAN client. See
[`docs/runtime/infisical-agent.md`](docs/runtime/infisical-agent.md)
for the compose snippet and the fail-mode matrix.

## Vast.ai worker image

See `docker/vast/`. Build + push from any host with Docker and a GitHub
token that has `write:packages`.

## Migration note (2026-05-15)

Moved from `kossoy/scribe` (private, archived) to `BeFeast/scribe-service`
(public) to attach the Greptile code-review engine.

## Releases

scribe-service uses [SemVer](https://semver.org/) (`MAJOR.MINOR.PATCH`) with a
label-driven, per-merge release pipeline.

- **Single source of truth:** the `version` field in `pyproject.toml`. Nothing
  else carries the canonical version.
- **Per-PR label:** every pull request carries exactly one `semver:*` label that
  declares the bump it should produce when merged:

  | Label | Bump | When |
  |---|---|---|
  | `semver:major` | `MAJOR` | Breaking API / behaviour change |
  | `semver:minor` | `MINOR` | Backward-compatible feature |
  | `semver:patch` | `PATCH` | Fix, docs, chore, refactor |

- **Default is `patch`:** an unlabeled PR is treated as `semver:patch`.
- **Cadence is per-merge, continuous:** every merge to `main` triggers a release.
  The pipeline bumps the `pyproject.toml` version according to the merged PR's
  label, creates a `vX.Y.Z` git tag, and publishes the corresponding release.
  There is no separate manual release step or batched release train — one merge,
  one version bump, one tag, one release.

Every release gets a dated `vX.Y.Z` section in [`CHANGELOG.md`](CHANGELOG.md),
listing the merged pull-request titles in the tag range. Cut one with:

```bash
uv run python scripts/generate_changelog.py vX.Y.Z --bump patch
```

This prepends the new section (newest first) from `git log <previous-tag>..HEAD`
and is idempotent — re-running for an already-recorded version is a no-op. Pass
`--from <tag>`, `--date YYYY-MM-DD`, or `--dry-run` to override the defaults.

## License

Personal homelab service. No public license terms — vendor-or-fork at will.
