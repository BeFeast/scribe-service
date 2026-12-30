from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "extension" / "chrome"


def read(path: str) -> str:
    return (EXTENSION / path).read_text(encoding="utf-8")


def test_manifest_v3_extension_contract() -> None:
    manifest = json.loads(read("manifest.json"))

    assert manifest["manifest_version"] == 3
    assert manifest["background"]["service_worker"] == "service_worker.js"
    assert manifest["options_page"] == "options.html"
    assert manifest["action"]["default_title"] == "Submit video to Scribe"
    assert {
        "activeTab",
        "alarms",
        "contextMenus",
        "cookies",
        "notifications",
        "storage",
    } <= set(manifest["permissions"])
    assert manifest["host_permissions"] == ["https://scribe.oklabs.uk/*"]
    assert set(manifest["optional_host_permissions"]) == {
        "https://*.youtube.com/*",
        "https://youtu.be/*",
        "http://*/*",
        "https://*/*",
    }
    assert manifest["icons"]["16"] == "icons/scribe-16.png"
    assert manifest["icons"]["48"] == "icons/scribe-48.png"
    assert manifest["icons"]["128"] == "icons/scribe-128.png"
    assert (EXTENSION / "icons" / "scribe-16.png").is_file()
    assert (EXTENSION / "icons" / "scribe-48.png").is_file()
    assert (EXTENSION / "icons" / "scribe-128.png").is_file()


def test_service_worker_uses_existing_jobs_api_and_video_flows() -> None:
    source = read("service_worker.js")

    assert 'const DEFAULT_BASE_URL = "https://scribe.oklabs.uk";' in source
    assert 'const SOURCE = "chrome-extension";' in source
    assert 'fetch(`${config.baseUrl}/jobs`' in source
    assert "const payload = { url, source: SOURCE };" in source
    assert "JSON.stringify(payload)" in source
    # The blind one-click submit is gone (#339): the toolbar opens a popup that
    # drives submit via messages instead of chrome.action.onClicked, and the
    # bare "is it http(s)" gate (isSubmittableUrl/HTTP_URL) is replaced by the
    # preflight classifier.
    assert "chrome.action.onClicked" not in source
    assert "isSubmittableUrl" not in source
    assert "HTTP_URL" not in source
    assert "chrome.runtime.onMessage.addListener" in source
    assert 'message?.type === "submit-active-tab"' in source
    assert "chrome.contextMenus.onClicked.addListener" in source
    assert 'id: "submit-page"' in source
    assert 'id: "submit-link"' in source
    assert 'id: "open-scribe"' in source
    assert "contexts: [\"action\"]" in source
    assert "info.linkUrl || info.pageUrl" in source


def test_service_worker_gates_submit_through_preflight() -> None:
    source = read("service_worker.js")

    # The pure gate logic lives in preflight.js, loaded via importScripts.
    assert 'importScripts("preflight.js")' in source
    assert "preflightHelpers" in source
    assert "fetchPreflight" in source
    assert "classifySubmit" in source
    assert "verdictMessage" in source
    # Toolbar popup submit flow — single-media auto-submits, else confirm.
    assert "async function submitActiveTab" in source
    assert "confirm: true" in source
    # Context-menu path is gated by preflight too (no silent container submit).
    assert 'verdict !== "submit"' in source


def test_manifest_opens_popup_and_bumps_version() -> None:
    manifest = json.loads(read("manifest.json"))

    # The toolbar action opens a popup (the confirm surface) instead of firing
    # chrome.action.onClicked and blind-submitting (#339).
    assert manifest["action"]["default_popup"] == "popup.html"
    # Version must be bumped past the pre-fix 0.1.0.
    parts = tuple(int(p) for p in str(manifest["version"]).split("."))
    assert parts > (0, 1, 0)
    # #378: the "Open Scribe queue" context-menu item bumped the extension
    # version past the pre-feature 0.2.0.
    assert parts >= (0, 3, 0)
    assert (EXTENSION / "popup.html").is_file()
    assert (EXTENSION / "popup.js").is_file()
    assert (EXTENSION / "preflight.js").is_file()


def test_popup_is_receipt_and_confirm_surface() -> None:
    html = read("popup.html")
    js = read("popup.js")

    assert 'src="popup.js"' in html
    assert "Submit anyway" in html
    assert 'type: "submit-active-tab"' in js
    assert "force" in js
    # Success receipt links to the job, same scheme as the notification path.
    assert "/#/jobs/" in js
    # No cookie/value leakage to devtools from popup logic either.
    assert "console.log" not in js


def test_extension_pages_have_csp_and_no_inline_script_style() -> None:
    # #350: extension HTML pages ship a Content-Security-Policy meta that
    # restricts script-src and style-src to 'self', so a compromised page
    # cannot load remote scripts or apply inline script/style.
    popup = read("popup.html")
    options = read("options.html")

    csp = 'http-equiv="Content-Security-Policy"'
    csp_policy = "script-src 'self'; style-src 'self'"
    assert csp in popup
    assert csp_policy in popup
    assert csp in options
    assert csp_policy in options

    # No inline <script> blocks (scripts must be external, script-src 'self').
    assert "<script>" not in popup
    assert "<script>" not in options
    # No inline <style> blocks — popup styles live in popup.css (#350).
    assert "<style" not in popup
    assert "<style" not in options
    # No inline event handlers (onclick=, onload=, …) which would violate CSP.
    for html in (popup, options):
        assert not any(
            f"on{evt}=" in html
            for evt in ("click", "load", "submit", "change", "input", "keydown")
        )
    # Popup styles were moved out to an external stylesheet.
    assert 'href="popup.css"' in popup
    assert (EXTENSION / "popup.css").is_file()
    assert 'href="options.css"' in options
    assert (EXTENSION / "options.css").is_file()


def test_preflight_module_is_pure_and_exports_gate() -> None:
    source = read("preflight.js")

    assert "function classifySubmit" in source
    assert "function fetchPreflight" in source
    assert "function verdictMessage" in source
    # single_media is the ONLY auto-submit signal (#339 correction).
    assert "preflightResult.single_media" in source
    # Pure module: no chrome.* reference so it loads under importScripts + bun.
    assert "chrome." not in source
    assert "module.exports" in source


def test_options_page_surfaces_last_authenticated_timestamp() -> None:
    html = read("options.html")
    source = read("options.js")

    # The options page surfaces when Scribe last accepted the saved token so an
    # operator can spot a silently-revoked token (#354).
    assert 'id="last-auth"' in html
    assert "renderLastAuth" in source
    assert "lastAuthenticatedAt" in source
    assert "Never authenticated." in source


def test_service_worker_records_last_authenticated_timestamp_on_success() -> None:
    source = read("service_worker.js")

    # Every successful Scribe 2xx (preflight or job create) records a device-
    # local timestamp the options page renders.
    assert "async function recordAuthenticatedAt" in source
    assert "chrome.storage.local.set({ lastAuthenticatedAt: new Date().toISOString() })" in source
    assert "await recordAuthenticatedAt()" in source
    # The timestamp is local-only — never synced to the cloud.
    assert "chrome.storage.sync.set({ lastAuthenticatedAt" not in source


def test_extension_docs_describe_preflight_confirm() -> None:
    docs = read("README.md")

    assert "GET /preflight" in docs
    assert "Submit anyway" in docs
    assert "https://www.youtube.com/" in docs
    assert "single" in docs.lower() and "video" in docs.lower()


def test_service_worker_has_open_scribe_queue_context_menu() -> None:
    # #378: right-clicking the toolbar action shows "Open Scribe queue", which
    # opens the configured baseUrl in a new tab. It is an early branch in the
    # contextMenus.onClicked handler and never enters the submit/preflight path.
    source = read("service_worker.js")

    assert 'id: "open-scribe"' in source
    assert 'title: "Open Scribe queue"' in source
    assert 'contexts: ["action"]' in source
    # The handler short-circuits before touching submit/preflight.
    assert 'if (info.menuItemId === "open-scribe") {' in source
    assert 'await chrome.tabs.create({ url: config.baseUrl });' in source
    # "Open Scribe queue" must not be wired into the page/link submit paths.
    assert source.count('id: "open-scribe"') == 1


def test_extension_docs_describe_open_scribe_queue_menu() -> None:
    docs = read("README.md")

    assert "Open Scribe queue" in docs
    assert 'contexts: ["action"]' in docs
    assert "baseUrl" in docs


def test_service_worker_reports_success_dedup_and_errors() -> None:
    source = read("service_worker.js")

    assert 'result.deduplicated ? "Already known to Scribe" : "Submitted to Scribe"' in source
    assert 'throw new Error("Scribe responded OK but returned no job ID.");' in source
    assert 'const jobUrl = `${baseUrl}/#/jobs/${result.job_id}`;' in source
    assert "chrome.notifications.onClicked.addListener" in source
    assert 'const NOTIFICATION_ICON = "icons/scribe-128.png";' in source
    assert "Could not reach Scribe" in source
    assert "Scribe rejected the URL" in source
    assert "formatHttpError(response.status, body, Boolean(config.bearerToken))" in source
    assert "formatDetail" in source
    assert "chrome.alarms.create(CLEAR_BADGE_ALARM" in source
    assert "setTimeout" not in source
    assert "chrome.permissions.request" not in source


def test_service_worker_sends_authorization_header_only_when_token_configured() -> None:
    source = read("service_worker.js")

    # The bearer token is a credential stored in device-local storage (never
    # cloud-synced); baseUrl is not secret and stays in sync.
    assert "chrome.storage.sync.get({ baseUrl: DEFAULT_BASE_URL })" in source
    assert 'chrome.storage.local.get({ bearerToken: "" })' in source
    assert "if (config.bearerToken) {" in source
    assert "headers.Authorization = `Bearer ${config.bearerToken}`;" in source
    assert 'bearerToken: ""' in source
    # The token must never be read from or written to chrome.storage.sync.
    assert "chrome.storage.sync.set" not in source


def test_service_worker_formats_401_and_403_auth_errors_for_notifications() -> None:
    source = read("service_worker.js")

    assert "function formatHttpError(status, body, tokenConfigured)" in source
    assert "status === 401" in source
    assert "Scribe authentication required (401)" in source
    assert "This Scribe URL requires authentication" in source
    assert "The saved bearer token was rejected" in source
    assert "status === 403" in source
    assert "Scribe authorization failed (403)" in source
    assert "This Scribe URL is protected" in source
    assert "The saved bearer token is invalid or does not allow this request" in source


def test_service_worker_distinguishes_cookie_gate_403() -> None:
    # #406: a 403 from the youtube_cookies owner-gate must show cookie-specific
    # guidance, not the misleading "add a bearer token" advice (a dead end on a
    # token-less trusted-LAN URL).
    source = read("service_worker.js")

    assert "function isCookieGateError(status, body)" in source
    # Match on the stable prefix of the server detail (routes.py).
    assert '.includes("youtube_cookies requires owner")' in source
    assert "Scribe rejected the YouTube cookies:" in source
    assert "only accepts cookies" in source
    assert "sign in and add an extension token." in source
    # The generic 403/401 guidance is still present for every other case.
    assert "This Scribe URL is protected" in source
    assert "Scribe authorization failed (403)" in source


def test_service_worker_offers_retry_without_cookies() -> None:
    # #406: the cookie-gate failure is tagged so both submit surfaces can offer a
    # one-click retry that resubmits the same URL with youtube_cookies omitted.
    source = read("service_worker.js")

    # createJob can drop the cookie attachment on demand and tags the gate error.
    assert "async function createJob(config, url, { includeCookies = true } = {})" in source
    assert "if (includeCookies && isYoutubeUrl(url)) {" in source
    assert "error.cookieGate = true;" in source
    # Popup path: submitActiveTab skips preflight on retry and surfaces cookieGate.
    assert "async function submitActiveTab({ force = false, noCookies = false } = {})" in source
    assert "createJob(config, url, { includeCookies: !noCookies })" in source
    assert "noCookies: Boolean(message.noCookies)" in source
    # Context-menu path: a notification button resubmits without cookies.
    assert "async function submitToScribe(url, { includeCookies = true } = {})" in source
    assert "createJob(config, url, { includeCookies })" in source
    assert "chrome.notifications.onButtonClicked.addListener" in source
    assert "submitToScribe(url, { includeCookies: false })" in source
    assert 'const RETRY_URLS_KEY = "cookieRetryUrls";' in source
    assert "async function getRetryUrls" in source
    assert 'title: "Retry without cookies"' in source


def test_notification_ids_are_collision_free_within_a_millisecond() -> None:
    # #406 review: two context-menu submits hitting the cookie gate in the same
    # millisecond must not share a notification id, or the later retry notice
    # overwrites the earlier one's stored URL and drops its retry button.
    source = read("service_worker.js")

    # A monotonic sequence suffix makes ids unique regardless of the clock.
    assert "function nextNotificationId(prefix)" in source
    assert "notificationSeq += 1;" in source
    assert "`${prefix}-${Date.now()}-${notificationSeq}`" in source
    # Both notification paths route through the unique-id helper.
    assert 'nextNotificationId("scribe-error")' in source
    assert "nextNotificationId(`scribe-job-${result.job_id}`)" in source
    # The old millisecond-only ids that could collide are gone.
    assert "`scribe-error-${Date.now()}`" not in source
    assert "`scribe-job-${result.job_id}-${Date.now()}`" not in source


def test_popup_offers_retry_without_cookies() -> None:
    html = read("popup.html")
    js = read("popup.js")

    assert 'id="retry"' in html
    assert "Retry without cookies" in html
    # The popup renders a retry surface for the cookie gate and resubmits without
    # cookies (force=true skips the confirm/preflight step).
    assert "function renderCookieGate" in js
    assert "response.cookieGate" in js
    assert "submitAndRender({ force: true, noCookies: true })" in js
    assert 'type: "submit-active-tab", force, noCookies' in js


def test_extension_docs_describe_cookie_gate_retry() -> None:
    docs = read("README.md")

    assert "youtube_cookies requires owner" in docs
    assert "Retry without cookies" in docs
    assert "only accepts cookies from a signed-in user" in docs
    assert "public download path" in docs


def test_options_store_base_url_and_optional_bearer_token_without_hardcoded_secret() -> None:
    html = read("options.html")
    source = read("options.js")

    assert 'id="base-url"' in html
    assert 'id="bearer-token"' in html
    assert 'type="password"' in html
    assert "Create a Chrome extension token in Scribe Settings" in html
    assert 'const DEFAULT_BASE_URL = "https://scribe.oklabs.uk";' in source
    # baseUrl is not secret and stays in sync; the bearer token is a
    # credential and lives in device-local storage only (#354).
    assert "chrome.storage.sync.get" in source
    assert "chrome.storage.sync.set" in source
    assert 'chrome.storage.local.get({ bearerToken: "", lastAuthenticatedAt: "" })' in source
    assert "chrome.storage.local.set({ bearerToken: bearerTokenInput.value.trim() })" in source
    assert "chrome.permissions.request" in source
    assert "bearerToken: bearerTokenInput.value.trim()" in source
    assert "sk-" not in source
    assert "ghp_" not in source
    # The token must never be persisted to chrome.storage.sync from options.
    assert "chrome.storage.sync.set({\n    baseUrl,\n    bearerToken" not in source


def test_extension_docs_include_install_and_manual_verification_checklist() -> None:
    docs = read("README.md")

    assert "No build step is required." in docs
    assert "Load unpacked" in docs
    assert "Manual Verification" in docs
    assert "toolbar action" in docs
    assert "Right-click a video link" in docs
    assert "A bearer token is required when the configured Scribe URL is protected" in docs
    assert "outside a trusted LAN" in docs
    assert "401/403 notification explains that auth is required" in docs
    assert "invalid bearer token" in docs
    assert "unreachable host" in docs
    assert "{Scribe base URL}/#/jobs/{job_id}" in docs
    assert "POST /jobs" in docs


def test_service_worker_collects_youtube_cookies_on_submit_without_caching() -> None:
    source = read("service_worker.js")

    assert 'importScripts("cookies.js")' in source
    assert "function isYoutubeUrl" in source
    assert "function collectYoutubeCookies" in source
    # Cookies are refreshed on every submit — no caching key, no storage write.
    assert "chrome.cookies.getAll" in source
    assert 'domain: ".youtube.com"' in source
    assert "isYoutubeUrl(url)" in source
    assert "payload.youtube_cookies = cookies" in source
    # Permission gate: the user must grant the optional host permission first.
    assert "chrome.permissions.contains" in source
    assert "https://*.youtube.com/*" in source
    # No cookie storage: never write cookie payloads back to chrome.storage.
    assert "chrome.storage.local.set({ cookies" not in source
    assert "chrome.storage.sync.set({ cookies" not in source


def test_service_worker_never_logs_cookie_values_or_names() -> None:
    sw = read("service_worker.js")
    cookies_js = read("cookies.js")

    # No console.log anywhere — we never want cookie values reaching devtools.
    for module_source in (sw, cookies_js):
        assert "console.log" not in module_source
        assert "console.debug" not in module_source
        assert "console.info" not in module_source


def test_cookies_module_serializer_contract() -> None:
    source = read("cookies.js")

    assert "function serializeCookiesToNetscape" in source
    assert "# Netscape HTTP Cookie File" in source
    assert "#HttpOnly_" in source
    # The serializer must use TAB delimiters per the Netscape format spec.
    assert "\\t" in source
    # Tabs and newlines in cookie names/values would corrupt the file —
    # the serializer must reject those lines.
    assert "containsTabOrNewline" in source


def test_options_page_exposes_youtube_cookie_grant_and_revoke() -> None:
    html = read("options.html")
    source = read("options.js")

    assert 'id="grant-youtube"' in html
    assert 'id="revoke-youtube"' in html
    assert "YouTube cookies" in html
    assert "https://*.youtube.com/*" in source
    assert "chrome.permissions.request" in source
    assert "chrome.permissions.remove" in source


def test_extension_docs_describe_youtube_cookie_flow() -> None:
    docs = read("README.md")

    assert "YouTube cookies" in docs
    assert "Enable YouTube cookies" in docs
    assert "https://*.youtube.com/*" in docs
    assert "youtube_cookies" in docs
    assert "never stored" in docs.lower() or "nothing is cached" in docs


# ---------------------------------------------------------------------------
# Netscape serializer unit tests (run the JS under bun).
# ---------------------------------------------------------------------------

_BUN_BIN = shutil.which("bun")


@pytest.mark.parametrize(
    ("value", "permission", "decision", "saved_url", "message"),
    [
        ("https://scribe.oklabs.uk", None, "deny", "https://scribe.oklabs.uk", "Saved."),
        (
            "http://192.0.2.10:13120/scribe/",
            "http://192.0.2.10:13120/*",
            "allow",
            "http://192.0.2.10:13120/scribe",
            "Saved.",
        ),
        (
            "https://scribe.example",
            "https://scribe.example:443/*",
            "deny",
            None,
            "Chrome did not grant access to https://scribe.example.",
        ),
        (
            "http://[2001:db8::1]:8080",
            "http://[2001:db8::1]:8080/*",
            "error",
            None,
            "Permission request failed.",
        ),
        ("https://*/", None, "allow", None, "Base URL must specify a single host."),
    ],
)
def test_options_requests_only_configured_origin_before_saving(
    value: str, permission: str | None, decision: str, saved_url: str | None, message: str
) -> None:
    if _BUN_BIN is None:
        pytest.skip("bun is required to run the options.js test")
    script = """
        const elements = {
          "#settings-form": { addEventListener: (_type, handler) => { save = handler; } },
          "#base-url": { value: input },
          "#bearer-token": { value: " example-token " },
          "#status": { style: {} },
        };
        let save;
        const calls = [];
        globalThis.document = {
          querySelector: (selector) => elements[selector],
          addEventListener: () => {},
        };
        globalThis.chrome = {
          permissions: {
            request: async ({ origins }) => {
              calls.push(["request", origins]);
              if (decision === "error") throw new Error("Permission request failed.");
              return decision === "allow";
            },
          },
          storage: {
            sync: { set: async (value) => calls.push(["sync", value]) },
            local: { set: async (value) => calls.push(["local", value]) },
          },
        };
        await import(optionsFile);
        await save({ preventDefault() {} });
        console.log(JSON.stringify({ calls, status: elements["#status"].textContent }));
    """
    prefix = (
        f"const input = {json.dumps(value)}, decision = {json.dumps(decision)}, "
        f"optionsFile = {json.dumps(str(EXTENSION / 'options.js'))};"
    )
    proc = subprocess.run(
        [_BUN_BIN, "-e", prefix + script], capture_output=True, text=True, timeout=30, check=False
    )
    assert proc.returncode == 0, proc.stderr
    expected_calls = []
    if permission:
        expected_calls.append(["request", [permission]])
    if saved_url:
        expected_calls.extend(
            [["sync", {"baseUrl": saved_url}], ["local", {"bearerToken": "example-token"}]]
        )
    assert json.loads(proc.stdout) == {"calls": expected_calls, "status": message}


def _run_serializer(cookies: list) -> str:
    """Execute serializeCookiesToNetscape via bun and return the result."""
    if _BUN_BIN is None:
        pytest.skip("bun is required to run the cookies.js serializer test")
    script = (
        f'const {{ serializeCookiesToNetscape }} = require("{EXTENSION / "cookies.js"}");\n'
        f"const cookies = {json.dumps(cookies)};\n"
        "process.stdout.write(serializeCookiesToNetscape(cookies));\n"
    )
    proc = subprocess.run(
        [_BUN_BIN, "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_serializer_empty_input_returns_empty_string() -> None:
    assert _run_serializer([]) == ""


def test_serializer_emits_netscape_header_and_tab_fields() -> None:
    out = _run_serializer(
        [
            {
                "name": "LOGIN_INFO",
                "value": "opaque",
                "domain": ".youtube.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "hostOnly": False,
                "session": False,
                "expirationDate": 2147483647.0,
            },
            {
                "name": "VISITOR_INFO1_LIVE",
                "value": "abc123",
                "domain": ".youtube.com",
                "path": "/",
                "secure": True,
                "httpOnly": False,
                "hostOnly": False,
                "session": True,
            },
        ],
    )
    assert out.startswith("# Netscape HTTP Cookie File")
    lines = [ln for ln in out.splitlines() if ln and not ln.startswith("# ")]
    assert lines == [
        "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t2147483647\tLOGIN_INFO\topaque",
        ".youtube.com\tTRUE\t/\tTRUE\t0\tVISITOR_INFO1_LIVE\tabc123",
    ]


def test_serializer_handles_host_only_cookie_without_leading_dot() -> None:
    out = _run_serializer(
        [
            {
                "name": "PREF",
                "value": "v",
                "domain": "youtube.com",
                "path": "/",
                "secure": False,
                "httpOnly": False,
                "hostOnly": True,
                "session": False,
                "expirationDate": 1900000000.0,
            },
        ],
    )
    body = [ln for ln in out.splitlines() if ln and not ln.startswith("#")]
    assert body == ["youtube.com\tFALSE\t/\tFALSE\t1900000000\tPREF\tv"]


def test_serializer_skips_cookies_with_tabs_or_newlines() -> None:
    out = _run_serializer(
        [
            {
                "name": "OK",
                "value": "good",
                "domain": ".youtube.com",
                "path": "/",
                "secure": True,
                "httpOnly": False,
                "hostOnly": False,
                "session": False,
                "expirationDate": 2000000000,
            },
            {
                "name": "BAD\tNAME",
                "value": "anything",
                "domain": ".youtube.com",
                "path": "/",
                "secure": True,
                "httpOnly": False,
                "hostOnly": False,
                "session": False,
                "expirationDate": 2000000000,
            },
            {
                "name": "ALSO_BAD",
                "value": "line\nbreak",
                "domain": ".youtube.com",
                "path": "/",
                "secure": True,
                "httpOnly": False,
                "hostOnly": False,
                "session": False,
                "expirationDate": 2000000000,
            },
        ],
    )
    lines = [ln for ln in out.splitlines() if ln and not ln.startswith("#")]
    assert lines == [".youtube.com\tTRUE\t/\tTRUE\t2000000000\tOK\tgood"]


# ---------------------------------------------------------------------------
# Preflight classifier unit tests (run the JS under bun) — the pure gate that
# replaces the bare http(s) check (#339).
# ---------------------------------------------------------------------------

_WATCH = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
_BASE_HOST = "scribe.oklabs.uk"
_SINGLE_MEDIA = {"supported": True, "single_media": True, "generic_only": False}
_CONTAINER = {"supported": True, "single_media": False, "generic_only": False}
_GENERIC_ONLY = {"supported": False, "single_media": False, "generic_only": True}
_UNSUPPORTED = {"supported": False, "single_media": False, "generic_only": False}


def _run_classify(url: str, base_host: str, preflight_result) -> str:
    """Execute classifySubmit via bun and return the verdict string."""
    if _BUN_BIN is None:
        pytest.skip("bun is required to run the preflight.js classifier test")
    script = (
        f'const {{ classifySubmit }} = require("{EXTENSION / "preflight.js"}");\n'
        f"const out = classifySubmit("
        f"{json.dumps(url)}, {json.dumps(base_host)}, {json.dumps(preflight_result)});\n"
        "process.stdout.write(String(out));\n"
    )
    proc = subprocess.run(
        [_BUN_BIN, "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_classify_single_media_submits() -> None:
    assert _run_classify(_WATCH, _BASE_HOST, _SINGLE_MEDIA) == "submit"


def test_classify_container_goes_to_confirm() -> None:
    # The YouTube home page lands here: supported (YoutubeRecommended) but not
    # single-media — must NOT auto-submit.
    assert _run_classify("https://www.youtube.com/", _BASE_HOST, _CONTAINER) == "confirm"


def test_classify_generic_only_goes_to_confirm() -> None:
    assert _run_classify("https://example.com/article", _BASE_HOST, _GENERIC_ONLY) == "confirm"


def test_classify_unsupported_refuses() -> None:
    assert _run_classify("https://example.com/article", _BASE_HOST, _UNSUPPORTED) == "refuse"


def test_classify_preflight_unavailable_goes_to_confirm() -> None:
    # Null verdict (timeout / network error / non-2xx) never hard-blocks.
    assert _run_classify(_WATCH, _BASE_HOST, None) == "confirm"


def test_classify_non_http_scheme_refuses() -> None:
    assert _run_classify("chrome://extensions", _BASE_HOST, None) == "refuse"


def test_classify_own_host_refuses_even_for_single_media() -> None:
    assert _run_classify(f"https://{_BASE_HOST}/#/jobs/1", _BASE_HOST, _SINGLE_MEDIA) == "refuse"
