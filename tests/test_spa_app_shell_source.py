from __future__ import annotations

import hashlib
import os
import re
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPA_SRC = ROOT / "web" / "spa" / "src"
DESIGN_EXPORT = ROOT / "design" / "scribe-redesign-2026-05-24" / "app"
STAGED_SOURCE = SPA_SRC / "design-source" / "app"
DESIGN_APP = SPA_SRC / "design-app"
# Default workshop location of the staged Claude design archive. The path is
# overridable via SCRIBE_DESIGN_ARCHIVE so a relocated asset does not break
# verification — mirrors scripts/check-design-source-parity.sh and avoids the
# hardcode class of failure described in docs/runbooks/design-archive-preflight.md.
DEFAULT_DESIGN_ARCHIVE = Path("/mnt/storage/src/Scribe.redesign.zip")
EXPECTED_DESIGN_ARCHIVE_SHA256 = (
    "3253d4d262b00a25bdb07bf4ff3c7112998b9b8ee917211438aa220bcdd9719a"
)


def design_archive_path() -> Path:
    """Resolve the staged design archive, honoring the SCRIBE_DESIGN_ARCHIVE override."""
    override = os.environ.get("SCRIBE_DESIGN_ARCHIVE")
    return Path(override) if override else DEFAULT_DESIGN_ARCHIVE
DESIGN_SOURCE_FILES = (
    "app.jsx",
    "command-palette.jsx",
    "data.jsx",
    "icons.jsx",
    "job-pages.jsx",
    "library.jsx",
    "ops.jsx",
    "settings.jsx",
    "shell.jsx",
    "styles.css",
    "transcript-detail.jsx",
    "tweaks-panel.jsx",
)


def read(path: str) -> str:
    return (SPA_SRC / path).read_text(encoding="utf-8")


def production_sources() -> str:
    parts: list[str] = []
    for path in SPA_SRC.rglob("*"):
        if path.is_file() and path.suffix in {".js", ".jsx", ".ts", ".tsx", ".css"}:
            if "design-source" in path.parts:
                continue
            parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts)


def test_design_export_source_is_staged_verbatim() -> None:
    staged_names = sorted(path.name for path in STAGED_SOURCE.glob("*") if path.is_file())
    export_names = sorted(path.name for path in DESIGN_EXPORT.glob("*") if path.is_file())

    assert staged_names == sorted(DESIGN_SOURCE_FILES)
    assert export_names == sorted(DESIGN_SOURCE_FILES)
    for name in DESIGN_SOURCE_FILES:
        assert (STAGED_SOURCE / name).read_text(encoding="utf-8") == (
            DESIGN_EXPORT / name
        ).read_text(encoding="utf-8")


def test_design_archive_path_honors_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SCRIBE_DESIGN_ARCHIVE overrides the default path; unset falls back to default."""
    monkeypatch.delenv("SCRIBE_DESIGN_ARCHIVE", raising=False)
    assert design_archive_path() == DEFAULT_DESIGN_ARCHIVE

    relocated = "/home/god/src/_assets/Scribe.redesign.zip"
    monkeypatch.setenv("SCRIBE_DESIGN_ARCHIVE", relocated)
    assert design_archive_path() == Path(relocated)


def test_staged_design_source_matches_claude_archive_when_available() -> None:
    archive = design_archive_path()
    if not archive.exists():
        pytest.skip(f"Design archive not available at {archive}")

    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert digest == EXPECTED_DESIGN_ARCHIVE_SHA256

    with zipfile.ZipFile(archive) as zf:
        archive_names = sorted(
            name.removeprefix("app/")
            for name in zf.namelist()
            if name.startswith("app/") and not name.endswith("/")
        )
        assert archive_names == sorted(DESIGN_SOURCE_FILES)
        for name in DESIGN_SOURCE_FILES:
            expected = zf.read(f"app/{name}").decode("utf-8")
            assert (STAGED_SOURCE / name).read_text(encoding="utf-8") == expected
            assert (DESIGN_EXPORT / name).read_text(encoding="utf-8") == expected


def test_old_visual_spa_source_was_removed_from_production_path() -> None:
    for path in (
        "DesignSystemPlayground.tsx",
        "components/CommandPalette.tsx",
        "components/ConfirmDialog.tsx",
        "components/FailureRow.tsx",
        "components/JobCard.tsx",
        "components/LogTail.tsx",
        "components/Markdown.tsx",
        "components/PipelineDiagram.tsx",
        "components/PrivateShareLinks.tsx",
        "components/ShellIcons.tsx",
        "components/Sidebar.tsx",
        "components/StatusChip.tsx",
        "components/TopBar.tsx",
        "pages/JobDetail.tsx",
        "pages/Library.tsx",
        "pages/Ops.tsx",
        "pages/Queue.tsx",
        "pages/Settings.tsx",
        "pages/Transcript.tsx",
        "shareTargets.ts",
    ):
        assert not (SPA_SRC / path).exists()

    for glue in (
        "hooks/useAuth.tsx",
        "hooks/useRoute.ts",
        "hooks/useTweaks.ts",
        "hooks/usePoll.ts",
        "hooks/useEventSource.ts",
        "lib/auth.ts",
        "lib/currency.ts",
    ):
        assert (SPA_SRC / glue).is_file()


def test_app_mounts_design_app_with_auth_route_and_tweaks_glue() -> None:
    main = read("main.jsx")
    index = (ROOT / "web" / "spa" / "index.html").read_text(encoding="utf-8")

    assert '<script type="module" src="/src/main.jsx"></script>' in index
    assert "AuthProvider" in main
    assert "useAuth" in main
    assert "useRoute" in main
    assert "useTweaks" in main
    assert "useScribeRuntime" in main
    assert "setRuntimeData" in main
    for module in (
        "./design-app/library.jsx",
        "./design-app/transcript-detail.jsx",
        "./design-app/job-pages.jsx",
        "./design-app/ops.jsx",
        "./design-app/settings.jsx",
        "./design-app/shell.jsx",
        "./design-app/command-palette.jsx",
    ):
        assert module in main
    for route in ('case "transcript"', 'case "queue"', 'case "job"', 'case "ops"', 'case "settings"'):
        assert route in main
    assert "TweaksPanel" not in main


def test_design_app_modules_keep_exported_route_structure() -> None:
    expected = {
        "library.jsx": ("export function LibraryPage", "function LibTable", "function LibFeed", "function LibCards", "function InFlightStrip"),
        "transcript-detail.jsx": ("export function TranscriptDetail", "function ShareSheet", "function PartialNotice", "function Markdown"),
        "job-pages.jsx": ("export function QueuePage", "export function JobDetail", "export function PipelineDiagram", "export function FailureRow"),
        "ops.jsx": ("export function OpsPage", "function Sparkline", "function StatusBars", "function SystemRow"),
        "settings.jsx": ("export function SettingsPage", "function AccessGroup", "function UserRow"),
        "shell.jsx": ("export function TopBar", "export function Sidebar"),
        "command-palette.jsx": ("export function CommandPalette", "Submit job", "Recent submissions"),
    }
    for file_name, markers in expected.items():
        source = (DESIGN_APP / file_name).read_text(encoding="utf-8")
        for marker in markers:
            assert marker in source
        assert "../components" not in source
        assert "../pages" not in source


def test_adapter_contract_is_non_visual_and_owns_backend_translation() -> None:
    adapters = read("design-app/adapters.js")
    api = read("design-app/api.jsx")

    for marker in (
        "export function adaptLibraryRow",
        "export function adaptTranscript",
        "export function adaptJob",
        "export function adaptFailure",
        "export function adaptOps",
        "export function adaptUsers",
    ):
        assert marker in adapters
    for forbidden in ("className", "style=", "gridTemplate", "fontFamily", "--accent", "border:"):
        assert forbidden not in adapters
    for endpoint in (
        '"/api/library?limit=100"',
        '"/api/jobs/active"',
        '"/api/jobs/recent-failures?limit=12"',
        '"/api/ops"',
        '"/api/jobs/" + id + "/log/stream"',
        '"/admin/jobs/" + id + "/cancel"',
        '"/admin/jobs/" + id + "/retry"',
        '"/api/auth/me"',
        '"/api/admin/users"',
        '"/transcripts/" + id',
        '"/jobs/" + route.params.id',
    ):
        assert endpoint in api
    assert "auth.protectedFetch" in api
    assert "auth.maybeAutoSignIn()" in api


def test_settings_appearance_is_the_only_variant_control_surface() -> None:
    settings = read("design-app/settings.jsx")
    source = production_sources()

    assert "<h2>Appearance</h2>" in settings
    assert "Field" in settings
    assert "Paper" in settings
    assert "Terminal" in settings
    assert "Console" in settings
    assert "Light" in settings
    assert "Dark" in settings
    assert '["compact","cozy","comfy"]' in settings
    assert "Choose the production appearance" in settings
    assert "floating Tweaks panel" not in settings
    assert "TweaksPanel" not in source
    assert ".tweaks-panel" not in source


def test_production_spa_polish_source_guards() -> None:
    source = production_sources()
    settings = read("design-app/settings.jsx")
    transcript = read("design-app/transcript-detail.jsx")

    assert "go.oklabs.uk" not in source
    assert "Transcript excerpt" not in transcript
    assert "<span>Transcript</span>" in transcript
    assert "display_currency" in settings
    assert "NIS / ILS" in settings
    assert "USD" in settings
    assert "EUR" in settings
    assert "public_base_url" in settings
    assert "/share/&lt;token&gt;" in settings


def test_usd_backed_spend_uses_shared_display_currency_conversion() -> None:
    data = read("design-app/data.js")
    currency = read("lib/currency.ts")
    settings = read("design-app/settings.jsx")
    source = production_sources()

    assert "convertUsdToDisplayCurrency as convertUsdAmount" in data
    assert "export function convertUsdToDisplayCurrency" in data
    assert "convertUsdAmount(Number(value), normalized)" in data
    assert "usdDisplayRates" in currency
    assert "convertUsdToDisplayCurrency(value, currency)" in currency
    assert "It does not perform FX conversion" not in source
    assert "Cap input saves canonical USD" in settings
    assert '<span className="muted mono" style={{fontSize: 12}}>USD</span>' in settings


def test_core_route_wiring_uses_real_backend_actions_where_present() -> None:
    transcript = read("design-app/transcript-detail.jsx")
    command = read("design-app/command-palette.jsx")
    settings = read("design-app/settings.jsx")
    api = read("design-app/api.jsx")

    assert 'auth.protectedFetch("/transcripts/" + t.id + "/resummarize"' in transcript
    assert 'auth.protectedFetch("/admin/transcripts/" + t.id' in transcript
    assert 'auth.protectedFetch("/api/transcripts/" + t.id + "/share-links"' in transcript
    # Copy for AI (#489): ai_transcript links with expiry, list and revoke.
    ai_links = read("design-app/ai-links.js")
    assert 'target_kind: "ai_transcript"' in ai_links
    assert 'AI_LINK_LABEL = "copy-for-ai"' in ai_links
    assert 'AI_EXPIRY_STORAGE_KEY = "scribe.copyForAi.expiry"' in ai_links
    assert "mintShareLink(aiLinkRequestBody(aiExpiry))" in transcript
    assert 'auth.protectedFetch("/api/share-links/" + link.id + "/revoke"' in transcript
    assert "activeAiLinks(await response.json())" in transcript
    # Clipboard calls start inside the click (Safari drops activation across await).
    clipboard = read("design-app/clipboard.js")
    assert "copyTextFromPromise(urlPromise)" in transcript
    assert "copyText(reuse)" in transcript
    assert "reusablePendingLink(pending, pendingKey)" in transcript
    assert 'setCopied("blocked:" + statusKey)' in transcript
    assert 'setCopied("err:" + statusKey)' in transcript
    assert 'statusKey: "ai"' in transcript
    assert 'new ClipboardItemCtor({ "text/plain": blob })' in clipboard
    assert 'doc.execCommand("copy")' in clipboard
    # The only Copy for AI entry point must be a native, keyboard-reachable button.
    assert "<CopyForAiItem onCopy={copyForAi}" in transcript
    assert '<button type="button" className="sh-item sh-item-button"' in transcript
    assert 'onClick={() => void copyForAi()}>' not in transcript
    assert 'copyFromEndpoint("/transcripts/" + t.id + "/summary.md"' in transcript
    assert 'copyFromEndpoint("/transcripts/" + t.id + "/transcript.md"' in transcript
    assert 'const path = "/transcripts/" + t.id + "/" + kind + ".md"' in transcript
    assert '<a onClick={() => navigate("library")}' in transcript
    assert '<button className="btn danger" onClick={() => void deleteTranscript()}' in transcript
    assert 'auth.protectedFetch("/jobs"' in command
    assert 'body: JSON.stringify({ url: videoUrl.url, source: "manual" })' in command
    assert "parseVideoUrl" in command
    assert "isJobView" in command
    assert 'fetchJson(auth, "/api/config"' in settings
    assert 'fetchJson(auth, "/api/prompts"' in settings
    assert 'fetchJson(auth, "/api/auth/extension-token"' in settings
    assert "navigator.clipboard.writeText(extensionTokenState.token)" in settings
    assert "/api/config/rotate-token" not in settings
    assert "configured server-side" not in settings
    assert "bearer-token rotation is not implemented yet" not in settings
    assert "POST /api/config/rotate-token is not implemented yet" not in settings
    assert "auth.signOut()" in settings
    assert "function clerkProfileAction()" in settings
    assert "openUserProfile" in settings
    assert "onClick={manageInClerk}" in settings
    assert "onClick={signOut}" in settings
    assert 'auth.protectedFetch("/api/prompts/" + promptVersion' in settings
    assert 'fetchJson(auth, "/api/admin/users"' in settings
    assert '"/api/admin/users/" + user.id + "/role"' in settings
    assert "SCRIBE_USERS" not in settings
    assert "fetchJson(auth" in api
    assert "auth.protectedFetch(\"/api/jobs/\" + id + \"/log/stream\"" in api
    assert "libraryTotal: 0" in api
    assert "libraryTotal: totalFromLibrary(library)" in api
    assert "function totalFromLibrary" in api
    assert "libraryTotal: runtime.libraryTotal" in read("main.jsx")
    assert "export let LIBRARY_TOTAL = 0" in read("design-app/data.js")
    assert "Math.max(LIBRARY_TOTAL, TRANSCRIPTS.length)" in read("design-app/data.js")
    assert "Math.max(LIBRARY_TOTAL, TRANSCRIPTS.length)" in read("design-app/library.jsx")
    assert "Math.max(LIBRARY_TOTAL, TRANSCRIPTS.length)" in read("design-app/shell.jsx")
    assert "currentJob.value?.id !== route.params.id" in api
    assert "setTimeout(load, 2000)" in api
    assert "export function isInFlight" in api
    assert "isInFlight(job.status)" in read("design-app/job-pages.jsx")
    assert "onCancelJob" in read("design-app/job-pages.jsx")
    assert "onRetryJob" in read("design-app/job-pages.jsx")
    assert "STATS.system" in read("design-app/ops.jsx")


def test_settings_access_region_uses_auth_me_role_as_visibility_source() -> None:
    settings = read("design-app/settings.jsx")
    api = read("design-app/api.jsx")
    main = read("main.jsx")

    assert "currentUser: null" in api
    assert 'fetchJson(auth, "/api/auth/me", controller.signal)' in api
    assert 'if (body?.role !== "admin") return [];' in api
    assert 'return fetchJson(auth, "/api/admin/users", controller.signal);' in api
    assert "currentUser: me" in api
    assert 'setCore((previous) => ({ ...previous, currentUser: null, users: [] }));' in api
    assert 'if (!controller.signal.aborted) setCore((previous) => ({ ...previous, currentUser: me }));' in api
    assert 'if (!controller.signal.aborted) setCore((previous) => ({ ...previous, currentUser: me, users: [] }));' in api
    assert "currentUser: runtime.currentUser" in main
    assert "currentUser={runtime.currentUser}" in main
    assert "export function canRenderAccessGroup(currentUser)" in settings
    assert 'return currentUser?.role === "admin";' in settings
    assert (
        '{canRenderAccessGroup(currentUser) && <AccessGroup initialUsers={runtimeUsers}/>}'
        in settings
    )
    assert "canWrite" not in settings


def test_transcript_summary_frontmatter_renders_as_properties_panel() -> None:
    transcript = read("design-app/transcript-detail.jsx")
    styles = read("styles.css")

    assert "function splitFrontmatter" in transcript
    assert "function SummaryBody" in transcript
    assert "function PropertiesPanel" in transcript
    assert '<SummaryBody src={t.summary_md}' in transcript
    assert '<Markdown src={summary.body}/>' in transcript
    assert '<Markdown src={t.summary_md}/>' not in transcript
    assert "className={open ? \"fm-panel\" : \"fm-panel collapsed\"}" in transcript
    assert 'aria-label="Summary properties"' in transcript
    assert 'navigate("library", { tag: value.target })' in transcript
    assert 'navigate("library", { tag: stripHash(item) })' in transcript

    for marker in (
        ".fm-panel",
        ".fm-header",
        ".fm-row",
        ".fm-pill",
        ".fm-link",
        ".fm-tag",
        ".fm-copy",
        ".fm-author",
        ".fm-handle",
        ".body-dimmed",
    ):
        assert marker in styles


def test_transcript_properties_renders_author_and_platform_rows() -> None:
    """Issue #269: Properties surfaces author (name + handle pill) and platform rows."""
    transcript = read("design-app/transcript-detail.jsx")
    icons = read("design-app/icons.jsx")
    styles = read("styles.css")

    # The author/author_handle/author_url frontmatter keys collapse into one row.
    assert "function AuthorValue" in transcript
    assert 'row.author' in transcript
    assert 'byKey["author"] || byKey["author_name"]' in transcript
    assert 'byKey["author_handle"]' in transcript
    assert 'byKey["author_url"]' in transcript
    assert 'authorSkip' in transcript
    # Author value: name links to channel URL + handle pill; gated on non-empty.
    assert '<span className="fm-author">' in transcript
    assert '<span className="fm-pill fm-handle">' in transcript
    assert 'target="_blank" rel="noreferrer"' in transcript
    # Platform row: icon + name, title-cased pill, gated on non-empty string.
    assert 'key === "platform"' in transcript
    assert 'function titleCasePlatform' in transcript
    assert '<span className="fm-pill">{titleCasePlatform(value)}</span>' in transcript
    # Icons used by the new rows (production-only additions, not in design export).
    assert "export const IconUser" in icons
    assert "export const IconGlobe" in icons
    assert "IconUser" in transcript
    assert "IconGlobe" in transcript
    for marker in (".fm-author", ".fm-handle"):
        assert marker in styles


def test_transcript_summary_copy_still_uses_full_markdown() -> None:
    transcript = read("design-app/transcript-detail.jsx")

    assert (
        'copyFromEndpoint("/transcripts/" + t.id + "/summary.md", "all", t.summary_md)'
        in transcript
    )
    assert (
        'copyFromEndpoint("/transcripts/" + t.id + "/summary.md", "summary", t.summary_md || "")'
        in transcript
    )
    assert 'const path = "/transcripts/" + t.id + "/" + kind + ".md"' in transcript


def test_production_sources_do_not_use_browser_native_dialogs_or_old_globals() -> None:
    source = production_sources()
    forbidden_dialog = re.compile(r"\b(?:window\.)?(alert|confirm|prompt)\s*\(")

    assert forbidden_dialog.search(source) is None
    assert "Object.assign(window" not in source
    assert "Math.random" not in source
    assert 'new Date("2026-05-16T09:45:32Z")' not in source
    assert "DesignSystemPlayground" not in source
    assert "library-hero" not in source
    assert "library-submit" not in source
