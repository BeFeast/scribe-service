// Clipboard helpers for copy actions that start from a click.
//
// Safari (WebKit) only lets a page write to the clipboard while the click's
// user activation is alive, and it drops that activation across `await`.
// So every helper here starts its clipboard call synchronously, in the same
// task as the click, and only then awaits. Callers must call them directly
// from the event handler, before their own first `await`.
//
// Some Safari builds also reject `clipboard.write()` outright while
// `writeText()` works, so a rejected `write()` is never the last attempt.

/** The clipboard refused the write; `text` is what should have been copied
 * (null when it never resolved), so the UI can offer it for manual copy. */
export class ClipboardBlockedError extends Error {
	constructor(text, cause) {
		super("clipboard blocked");
		this.name = "ClipboardBlockedError";
		this.text = text ?? null;
		if (cause !== undefined) this.cause = cause;
	}
}

export function isClipboardBlocked(error) {
	return error instanceof ClipboardBlockedError;
}

function defaultClipboard() {
	return globalThis.navigator?.clipboard ?? null;
}

/** Last resort: copy through a hidden textarea and `execCommand("copy")`.
 * Returns true when the browser reports success. Restores focus and the
 * previous selection. */
export function execCommandCopy(text, doc = globalThis.document) {
	if (!doc?.body || typeof doc.execCommand !== "function") return false;
	const active = doc.activeElement;
	const selection = doc.getSelection ? doc.getSelection() : null;
	const ranges = [];
	if (selection) {
		for (let index = 0; index < selection.rangeCount; index += 1) {
			ranges.push(selection.getRangeAt(index));
		}
	}
	const area = doc.createElement("textarea");
	area.value = text;
	area.setAttribute("readonly", "");
	area.setAttribute("aria-hidden", "true");
	// Off-screen but rendered: iOS ignores display:none / zero-size fields.
	area.style.position = "fixed";
	area.style.top = "0";
	area.style.left = "-9999px";
	area.style.opacity = "0";
	area.style.fontSize = "16px"; // avoids iOS zoom on focus
	doc.body.appendChild(area);
	let ok = false;
	try {
		area.focus();
		area.select();
		if (typeof area.setSelectionRange === "function") {
			area.setSelectionRange(0, text.length);
		}
		ok = doc.execCommand("copy") === true;
	} catch {
		ok = false;
	} finally {
		area.remove();
		if (selection && ranges.length) {
			selection.removeAllRanges();
			for (const range of ranges) selection.addRange(range);
		}
		if (active && typeof active.focus === "function") {
			try {
				active.focus({ preventScroll: true });
			} catch {
				// Focus restore is cosmetic.
			}
		}
	}
	return ok;
}

async function writeTextOrExec(text, clipboard, doc) {
	let lastError;
	if (clipboard && typeof clipboard.writeText === "function") {
		try {
			await clipboard.writeText(text);
			return;
		} catch (error) {
			lastError = error;
		}
	}
	if (execCommandCopy(text, doc)) return;
	throw new ClipboardBlockedError(text, lastError);
}

/** Copy text that is already known. Call it straight from the click
 * handler: `writeText` starts synchronously, the textarea fallback runs only
 * if it rejects. Rejects with ClipboardBlockedError. */
export function copyText(
	text,
	{ clipboard = defaultClipboard(), doc = globalThis.document } = {},
) {
	return writeTextOrExec(String(text), clipboard, doc);
}

/** Copy text that is still being fetched, e.g. a share link the click just
 * asked the server to create.
 *
 * `clipboard.write()` gets a ClipboardItem whose value is a promise, called
 * synchronously so it keeps the click's activation (Safari, Chromium).
 * Where that is unsupported or rejected, falls back to `writeText`, then to
 * the textarea. Resolves with the text. Rejects with the text promise's own
 * error when the request fails, or ClipboardBlockedError (carrying the text)
 * when every clipboard path is refused. */
export async function copyTextFromPromise(
	textPromise,
	clipboard = defaultClipboard(),
	ClipboardItemCtor = globalThis.ClipboardItem,
	doc = globalThis.document,
) {
	const source = Promise.resolve(textPromise);
	// A request failure is reported through `await source` below.
	source.catch(() => {});
	let writeError;
	if (
		clipboard &&
		typeof clipboard.write === "function" &&
		typeof ClipboardItemCtor === "function"
	) {
		try {
			const blob = source.then(
				(text) => new Blob([String(text)], { type: "text/plain" }),
			);
			blob.catch(() => {});
			const item = new ClipboardItemCtor({ "text/plain": blob });
			await clipboard.write([item]);
			return await source;
		} catch (error) {
			writeError = error;
		}
	}
	const text = await source;
	try {
		await writeTextOrExec(String(text), clipboard, doc);
	} catch (error) {
		throw new ClipboardBlockedError(text, error?.cause ?? writeError);
	}
	return text;
}

/** Select the text from `start` through `end` (default: `start` alone) so
 * the user is one ⌘C, or a long-press, away from copying it. Returns true
 * when something was selected. */
export function selectElementText(
	start,
	end = start,
	doc = globalThis.document,
) {
	if (!start || !doc?.createRange || !doc.getSelection) return false;
	try {
		const range = doc.createRange();
		if (end && end !== start) {
			range.setStartBefore(start);
			range.setEndAfter(end);
		} else {
			range.selectNodeContents(start);
		}
		const selection = doc.getSelection();
		selection.removeAllRanges();
		selection.addRange(range);
		return true;
	} catch {
		return false;
	}
}

/** A link minted by an earlier click whose copy was blocked, reused when
 * the next click asks for the same thing (same expiry / visibility), so a
 * retry never creates a second link. */
export function reusablePendingLink(pending, key) {
	if (!pending || !pending.url) return null;
	return pending.key === key ? pending.url : null;
}
