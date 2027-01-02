# Changelog

All notable changes to this project are documented here. Each `vX.Y.Z`
section is generated per release from the merged pull-request titles in the
tag range. See the README for how a release is cut.

## [v0.36.0] - 2027-01-02

_Bump: minor_

- feat(api): say before a submission whether a video is known and what it costs (#624)

## [v0.35.10] - 2027-01-01

_Bump: patch_

- chore(deps): bump fastapi to 0.170.3 (#622)

## [v0.35.9] - 2027-01-01

_Bump: patch_

- fix(segments): restrict covers_text token splits to spaceless scripts (#621)
- fix(segments): preserve partial word timestamps in _api_word (#620)

## [v0.35.8] - 2027-01-01

_Bump: patch_

- chore(deps): bump fastapi to 0.170.2 (#617)

## [v0.35.7] - 2027-01-01

_Bump: patch_

- Document Infisical env-file permissions and volume isolation (#616)

## [v0.35.6] - 2026-12-31

_Bump: patch_

- chore(deps): update boto3 and botocore to 1.45.9 (#615)

## [v0.35.5] - 2026-12-31

_Bump: patch_

- chore(deps): bump fastapi 0.169.1 -> 0.170.1 (#614)

## [v0.35.4] - 2026-12-31

_Bump: patch_

- fix(segments): preserve ElevenLabs word timings on speaker change without spacing (#613)

## [v0.35.3] - 2026-12-31

_Bump: patch_

- chore(deps): update annotated-types to 0.9.0 (#612)

## [v0.35.2] - 2026-12-31

_Bump: patch_

- fix(extension): custom Scribe origin permission contract (#611)

## [v0.35.1] - 2026-12-30

_Bump: patch_

- chore(deps): bump fastapi 0.168.5 -> 0.169.1 (#610)

## [v0.35.0] - 2026-12-29

_Bump: minor_

- feat(api): per-segment word timings (?include=words) (#609)

## [v0.34.57] - 2026-12-29

_Bump: patch_

- chore(deps): update python-dotenv to 1.2.5 (#607)
- ci: route Forgejo CI test job to light runner

## [v0.34.56] - 2026-12-28

_Bump: patch_

- chore(deps): update fastapi to 0.168.5 (#605)
- ci: revert Forgejo CI test job back to ubuntu-latest
- ci: match non-github server_url for Forgejo light runner
- ci: route Forgejo CI test job to light runner

## [v0.34.55] - 2026-12-28

_Bump: patch_

- chore(deps): update markdown to 3.11.5 (#602)

## [v0.34.54] - 2026-12-27

_Bump: patch_

- chore(deps): update Vite to 8.4.6 (#601)

## [v0.34.53] - 2026-12-26

_Bump: patch_

- chore(deps): update psycopg to 3.3.11 (#600)

## [v0.34.52] - 2026-12-26

_Bump: patch_

- chore(deps): update node docker tag to v26.15.1 with libatomic1 (#599)

## [v0.34.51] - 2026-12-26

_Bump: patch_

- chore(deps): update infisical/cli docker tag to v0.46.4 (#598)

## [v0.34.50] - 2026-12-26

_Bump: patch_

- chore(deps): pin postgres:18.7-alpine digest in backup image (#597)

## [v0.34.49] - 2026-12-25

_Bump: patch_

- chore(deps): pin infisical/cli to current PROD version and digest (#596)

## [v0.34.48] - 2026-12-25

_Bump: patch_

- chore(deps): pin deno from official multi-arch image (#595)

## [v0.34.47] - 2026-12-25

_Bump: patch_

- Bump package version in `pyproject.toml` and `uv.lock` for Node 24 LTS runtime release (#594)

## [v0.34.46] - 2026-12-25

_Bump: patch_

- chore(deps): replace end-of-life Node 20 with pinned Node 24 LTS (#594)

## [v0.34.45] - 2026-12-25

_Bump: patch_

- ci: pin remaining workflow actions to verified commits (#593)

## [v0.34.44] - 2026-12-25

_Bump: patch_

- chore(deps): refresh boto3, botocore and biome (#592)

## [v0.34.43] - 2026-12-25

_Bump: patch_

- chore: bump pyproject.toml version to 0.34.42

## [v0.34.42] - 2026-12-25

_Bump: patch_

- chore(deps): bump pygments 2.21.0 -> 2.21.1 (#591)

## [v0.34.41] - 2026-12-25

_Bump: patch_

- ci: upgrade actions/cache to v6.1.0 (#590)

## [v0.34.40] - 2026-12-25

_Bump: patch_

- chore(deps): update @vitejs/plugin-react to 6.4.0 (#589)

## [v0.34.39] - 2026-12-25

_Bump: patch_

- chore(deps): refresh boto3, botocore and s3transfer locks (#588)

## [v0.34.38] - 2026-12-25

_Bump: patch_

- ci: upgrade setup-uv to v10.4.2 (#587)

## [v0.34.37] - 2026-12-24

_Bump: patch_

- chore(deps): refresh FastAPI and Vite locks (#586)

## [v0.34.36] - 2026-12-24

_Bump: patch_

- ci: run the real FFmpeg tests and fail when the binaries are missing (#585)

## [v0.34.35] - 2026-12-24

_Bump: patch_

- Arm the Vast forecast cooldown only after a delivered alert (#583)

## [v0.34.34] - 2026-12-24

_Bump: patch_

- Project the Vast cap only from sustained Scribe instance burn (#581)

## [v0.34.33] - 2026-12-23

_Bump: patch_

- ci: keep GitHub-hosted dependency checks manual in Renovate (#579)

## [v0.34.32] - 2026-12-23

_Bump: patch_

- docs(agents): build-slot recipe with measured memory and docker only where needed (#578)

## [v0.34.31] - 2026-12-23

_Bump: patch_

- Send one recovery alert when the download canary turns green after RED (#577)

## [v0.34.30] - 2026-12-23

_Bump: patch_

- chore(deps): bump codex CLI to 0.180.0 and cap the Python image at 3.12 (#575)

## [v0.34.29] - 2026-12-23

_Bump: patch_

- chore(deps): bump codex CLI to 0.179.0 and refresh the Python 3.12 base digest (#574)

## [v0.34.28] - 2026-12-23

_Bump: patch_

- chore(deps): bump uv to 0.14.0 and refresh uv.lock (#573)

## [v0.34.27] - 2026-12-23

_Bump: patch_

- chore(deps): bump bun to 1.5.0 and playwright-core to 1.66.1, refresh bun locks (#572)

## [v0.34.26] - 2026-12-23

_Bump: patch_

- Fall back to web_embedded when YouTube bot-walls the default yt-dlp clients (#571)

## [v0.34.25] - 2026-12-18

_Bump: patch_

- chore(deps): lock-file maintenance — boto3/botocore/fastapi patch bumps (#568)

## [v0.34.24] - 2026-12-18

_Bump: patch_

- Classify Codex CLI retry exhaustion on HTTP 429 (#567)

## [v0.34.23] - 2026-12-18

_Bump: patch_

- Track the Dockerfile Codex CLI pin in Renovate (#566)

## [v0.34.22] - 2026-12-18

_Bump: patch_

- Measure summary preparation and HTTP request time (#565)

## [v0.34.21] - 2026-12-17

_Bump: patch_

- ci: upgrade checkout to v7.0.1 (#564)

## [v0.34.20] - 2026-12-17

_Bump: patch_

- Align CI uv with the runtime version (#563)

## [v0.34.19] - 2026-12-17

_Bump: patch_

- Update runtime uv and keep Debian Bookworm (#562)

## [v0.34.18] - 2026-12-17

_Bump: patch_

- chore(deps): lock file maintenance (fastapi 0.168.2, ruff 0.17.8) (#561)

## [v0.34.17] - 2026-12-17

_Bump: patch_

- fix(canary): recheck once an hour after a red download canary run (#560)

## [v0.34.16] - 2026-12-17

_Bump: patch_

- perf(download): cap transcription audio bitrate at 96 kbps (#558)

## [v0.34.15] - 2026-12-17

_Bump: patch_

- chore(deps): bump python-multipart 0.0.35 -> 0.0.36 (#557)

## [v0.34.14] - 2026-12-17

_Bump: patch_

- perf(transcribe): raise ElevenLabs direct-upload threshold to 64 MB and time prepare phase (#556)

## [v0.34.13] - 2026-12-17

_Bump: patch_

- chore(deps): bump python-multipart to 0.0.35 (#555)

## [v0.34.12] - 2026-12-16

_Bump: patch_

- chore(deps): bump boto3 and botocore to 1.45.2 (#554)

## [v0.34.11] - 2026-12-16

_Bump: patch_

- chore(deps): bump uvicorn to 0.58.0 (#553)

## [v0.34.10] - 2026-12-16

_Bump: patch_

- chore(deps): bump websockets to 17.4 and python-dateutil to 4.0.0 (#552)

## [v0.34.9] - 2026-12-16

_Bump: patch_

- chore(deps): lock file maintenance (Python patch/minor, vite 8.4.4) (#551)

## [v0.34.8] - 2026-12-15

_Bump: patch_

- fix(ci,tests): Postgres ephemeral port and transcribe timeout flake (#550)

## [v0.34.7] - 2026-12-15

_Bump: patch_

- test(obs): stub Chhoto probe in rollcall unit tests (#549)

## [v0.34.6] - 2026-12-15

_Bump: patch_

- test: close test HTTPErrors, skip requires-python Renovate lookup, patch uv.lock refresh (#548)

## [v0.34.5] - 2026-12-15

_Bump: patch_

- Log download transient retries and the run outcome (#547)

## [v0.34.4] - 2026-12-15

_Bump: patch_

- chore(deps): bump fastapi to 0.168.1 and sqlalchemy to 2.1.10 (#546)

## [v0.34.3] - 2026-12-15

_Bump: patch_

- feat(obs): finer stage-duration buckets and hosted transcribe phase histogram (#545)

## [v0.34.2] - 2026-12-15

_Bump: patch_

- chore(deps): refresh SPA and Python lockfiles within existing ranges (#544)

## [v0.34.1] - 2026-12-15

_Bump: patch_

- chore(deps): patch vulnerable Python packages in uv.lock and enable Renovate OSV/lock maintenance (#543)

## [v0.34.0] - 2026-12-15

_Bump: minor_

- chore(spa): upgrade React 18.3.1 → 19.3.1 (#540)

## [v0.33.1] - 2026-12-15

_Bump: patch_

- Guard Ops spend sparkline against NaN SVG geometry (#542)

## [v0.33.0] - 2026-12-15

_Bump: minor_

- Count transient yt-dlp retries and their outcomes in /metrics (#539)

## [v0.32.18] - 2026-12-14

_Bump: patch_

- chore(renovate): leave yt-dlp to the weekly ytdlp-bump workflow

## [v0.32.17] - 2026-12-14

_Bump: patch_

- fix(ci): parse yt-dlp versions with packaging in the weekly bump

## [v0.32.16] - 2026-12-14

_Bump: patch_

- chore(spa): upgrade @biomejs/biome to v2.6.11 (#534)

## [v0.32.15] - 2026-12-14

_Bump: patch_

- perf(download): single-pass yt-dlp invocation and trim redundant download sleeps (#537)

## [v0.32.14] - 2026-12-14

_Bump: patch_

- chore(deps): bump yt-dlp to 2026.12.12 (#535)

## [v0.32.13] - 2026-12-14

_Bump: patch_

- perf: raise ElevenLabs direct-upload threshold and async post-STT refresh (#536)

## [v0.32.12] - 2026-12-13

_Bump: patch_

- chore(renovate): pin postgres docker tag to <19
- chore(deps): update dependency playwright-core to v1.66.0 (#531)

## [v0.32.11] - 2026-12-13

_Bump: patch_

- perf: skip redundant WAV transcode for hosted transcription providers (#533)

## [v0.32.10] - 2026-12-11

_Bump: patch_

- perf: wake idle workers after queue commits (#530)

## [v0.32.8] - 2026-12-11

_Bump: patch_

- Reuse YouTube formats from the metadata probe (#528)

## [v0.32.7] - 2026-12-10

_Bump: patch_

- fix: non-YouTube URLs (Vimeo player URL, curl-cffi) and transcript source link (#524)

## [v0.32.6] - 2026-12-06

_Bump: patch_

- chore(deps): update bgutil PO-token provider pair to 2.0.2

## [v0.32.5] - 2026-12-06

_Bump: patch_

- chore(spa): upgrade vite to v8, @vitejs/plugin-react to v6 and typescript to v7 (#522)

## [v0.32.4] - 2026-12-06

_Bump: patch_

- chore(deps): update yt-dlp to 2026.12.6

## [v0.32.3] - 2026-12-05

_Bump: patch_

- Retry GitHub mirror tag pushes and skip tags already published (#516)

## [v0.32.2] - 2026-12-05

_Bump: patch_

- Publish canonical tag objects and GitHub Releases from the Forgejo publisher (#515)

## [v0.32.1] - 2026-12-05

_Bump: patch_

- fix(titles): keep previously cleaned transcript titles during backfill (#514)

## [v0.32.0] - 2026-12-05

_Bump: minor_

- fix(auth): mint extension tokens only from a Clerk user session on the trusted LAN (#512)

## [v0.31.0] - 2026-12-05

_Bump: minor_

- fix(titles): strip more social decoration and ship the title backfill command (#513)

## [v0.30.1] - 2026-12-04

_Bump: patch_

- fix(web): stop transcript detail polling once the summary state is terminal (#511)

## [v0.30.0] - 2026-12-04

_Bump: minor_

- Delay operator retry until a tripped transcription chain cools down (#510)

## [v0.29.5] - 2026-12-04

_Bump: patch_

- chore: scrub LAN addresses from docs, examples and defaults (#509)

## [v0.29.4] - 2026-12-04

_Bump: patch_

- fix(auth): require auth and owner scoping on /classic and /feed.xml (#508)

## [v0.29.3] - 2026-12-04

_Bump: patch_

- fix(auth): never derive client IP from X-Forwarded-For without trusted proxies (#506)

## [v0.29.2] - 2026-12-04

_Bump: patch_

- Require an active Scribe admin for operator routes (#507)

## [v0.29.1] - 2026-12-04

_Bump: patch_

- feat(alerts): log every alert that reached the operator (#505)

## [v0.29.0] - 2026-12-04

_Bump: minor_

- fix(web): allow optional Clerk sign-in on trusted LAN (#464)

## [v0.28.0] - 2026-12-04

_Bump: minor_

- feat(alerts): visible alert channel, failure-streak and breaker-trip alerts (#504)

## [v0.27.2] - 2026-12-04

_Bump: patch_

- chore(deps): update minor and patch updates (#444)

## [v0.27.1] - 2026-12-02

_Bump: patch_

- feat: ElevenLabs credit guards scale with the plan limit (#503)

## [v0.27.0] - 2026-12-02

_Bump: minor_

- feat: ElevenLabs transcription provider with credit guards; keep timestamps (#502)

## [v0.26.0] - 2026-12-02

_Bump: minor_

- feat: Groq whisper-large-v3-turbo as a hosted transcription fallback (#501)

## [v0.25.7] - 2026-12-02

_Bump: patch_

- fix: stop the recurring job failures (Vast host reputation, CUDA reruns, yt-dlp bump, non-media URLs) (#500)

## [v0.25.6] - 2026-11-29

_Bump: patch_

- fix(spa): keep Share sheet copies working when Safari blocks the clipboard (#499)

## [v0.25.5] - 2026-11-24

_Bump: patch_

- fix(vast): rerun once after a market SSH failure (#498)

## [v0.25.4] - 2026-11-24

_Bump: patch_

- fix(spa): display the owning transcript job ID (#497)

## [v0.25.3] - 2026-11-24

_Bump: patch_

- Add production acceptance scenarios for Scribe (#495)

## [v0.25.2] - 2026-11-24

_Bump: patch_

- fix(summary): replace retired freellmapi link in the default chain with cliproxy
- ci: pin uv 0.13.9 so setup-uv skips the GitHub API
- docs: rewrite AGENTS.md per the shared agent template

## [v0.25.1] - 2026-11-12

_Bump: patch_

- fix(share): serve post caption and mark empty transcripts in AI links (#491)

## [v0.25.0] - 2026-11-12

_Bump: minor_

- feat(share): Copy for AI transcript links (#490)

## [v0.24.0] - 2026-11-12

_Bump: minor_

- fix(titles): bound social captions and reuse summary headings (#488)

## [v0.23.14] - 2026-10-05

_Bump: patch_

- fix(summary): safe provider failures and transcript recovery (#485)

## [v0.23.13] - 2026-09-25

_Bump: patch_

- chore: point reference pinned-GPU config at instance 52531208 (#483)

## [v0.23.12] - 2026-09-25

_Bump: patch_

- fix(vast): fall back to market Vast when pinned GPU is unreachable (#474)

## [v0.23.11] - 2026-09-11

_Bump: patch_

- fix(vast): drop unused pytest import in pinned GPU tests
- fix(vast): pin Scribe to live Lane 1 GPU 49973633
- feat(vast): try always-on meeting GPU before market rent (#451)
- fix(vast): drop verified-only offer filter

## [v0.1.0] - 2026-06-05

_Bump: patch_

- feat(downloader): jittered backoff + structured error reasons (#310) (#325)
- feat(downloader): bgutil PO-token provider sidecar + yt-dlp plugin (#309) (#324)
- feat(downloader): thread per-job YouTube cookies via 0600 temp (#313) (#323)
- feat(extension): forward youtube.com cookies on submit (#314) (#321)
- feat(brand): add Field icon set + replace karaoke-identical extension placeholders (#320)
- feat(api): accept optional per-job youtube_cookies on POST /jobs (#312) (#318)
- feat(downloader): pin yt-dlp + nightly download canary + rollback runbook (#317)
- fix(spa): mobile Job detail surfaces failure reason + Retry (#306) (#316)
- fix(summary): strip unclosed leading code fence before frontmatter (#305)
- fix(spa): cmd+k Watch pipeline opens real job id, not hardcoded 218 (#303)
- fix(backups): nightly backup stale — dup cron, prune SIGPIPE, .md export 401 (#301)
- fix(spa): mobile Library stale-after-login + scrollable tag filter + friendlier user fallback (#299)
- fix(spa): mobile Settings segmented overflow + auth-gate narrow-width layout (#298)
- fix(spa): rebuild corrupted mobile Wave 2 CSS + relocate large title + strip summary frontmatter (#297)
- feat(spa): mobile Transcript detail + Share sheet — real share actions (Wave 2b) (#294)
- feat(spa): mobile Settings — grouped inset list, Appearance matrix, Access sub-view (Wave 2e) (#293)
- feat(spa): mobile Capture sheet — paste-URL → real POST /jobs (Wave 2f) (#292)
- feat(spa): mobile Queue + Job detail — pipeline rails, real telemetry (Wave 2c) (#287)
- feat(spa): mobile Library — feed cards, search, segment filter (Wave 2a) (#286)
- fix(api): dedup partial transcripts on POST /jobs and enqueue summary-only retry (#265) (#291)
- feat(spa): mobile Ops dashboard — metric grid, sparkline, real telemetry (Wave 2d) (#285)
- fix(spa): apply viewport-fit=cover to the Jinja spa.html template (#284)
- feat(spa): mobile app shell — useIsMobile, tab bar, collapsing navbar, real badges (Wave 1) (#283)
- feat(spa): mobile foundation — recipes, viewport, CI guard, QA matrix (Wave 0) (#282)
- feat(vast): fast-fail bad offers + per-job host blacklist (#273)
- fix(spa): partial-banner copy is provider-agnostic (#272)
- feat(metadata): capture and surface video author/channel in transcript (#270)
- fix(spa): collapse transcript Properties panel by default (#268)
- feat(admin): clear/delete jobs from Job detail and History (failed + done) (#267)
- fix(infisical-agent): drop SCRIBE_SUMMARY_PROVIDERS from rendered env-file (#264)
- fix(summary): stop resummarize/dry-run 500; correct Infisical agent template (#263)
- feat: resilient Infisical secret delivery via Agent sidecar (#261) (#262)
- fix: harden Vast offer selection + add monthly cap (#254) (#260)
- fix(spa): surface recent failures via rolling 24h window (#256)
- fix: render real job log in PIPELINE LOG, drop codex/RTX 4090 mock (#255) (#259)
- feat: add /api/jobs history endpoint + History SPA page (#249) (#253)
- feat: wire DELETE /admin/jobs into the SPA failure list (#248) (#252)
- fix: drop claude from default summary chain; correct freellmapi key comment (#251)
- feat: codex/claude/freellmapi summary fallback chain (#240) (#246)
- feat: circuit breaker + Prometheus metrics for summary providers (#241) (#244)
- feat: add vast burn-rate alert (#237)
- feat: add Vast orphan reaper (#230) (#238)
- fix: persist and verify Vast instance cleanup (#229) (#239)
- feat: per-provider summary shape validator + canonicalization (#242) (#243)
- Add wallclock timeout for whisper transcribe (#236)
- Persist scribe logs in journald (#235)
- fix: show full library total in nav and header (#234)
- fix: hide access settings for non-admin users (#227) (#228)
- Skip sign-in gate on trusted network (#225)
- Auth gate bootstrap loading states (#223)
- auth: route Clerk profile through Account Portal (#221) (#222)
- auth: handle unauthenticated SPA auth miss (#219) (#220)
- feat: wire Settings access actions (#217)
- bug: convert USD-backed spend display currency (#215) (#216)
- feat(spa): render summary frontmatter properties (#214)
- fix: polish share links and currency display (#212)
- feat: wire Settings admin config and prompts (#205) (#209)
- feat: wire queue job ops live actions (#204) (#210)
- test: harden final visual QA guards (#206) (#208)
- feat: wire transcript advanced actions (#203) (#207)
- feat: reset SPA to Claude Design source
- chore: stage Scribe design source baseline
