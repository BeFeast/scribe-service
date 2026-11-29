import { describe, expect, test } from "bun:test";

import {
	ClipboardBlockedError,
	copyText,
	copyTextFromPromise,
	execCommandCopy,
	isClipboardBlocked,
	reusablePendingLink,
	selectElementText,
} from "../src/design-app/clipboard.js";

class FakeClipboardItem {
	items: Record<string, Promise<Blob>>;
	constructor(items: Record<string, Promise<Blob>>) {
		this.items = items;
	}
}

// Models WebKit: the click's user activation lives only for the current task.
// Any clipboard call made after an `await` is refused with NotAllowedError.
function safariClipboard({ writeWorks }: { writeWorks: boolean }) {
	let active = true;
	queueMicrotask(() => {
		active = false;
	});
	const calls: string[] = [];
	const written: string[] = [];
	const notAllowed = () =>
		Object.assign(new Error("The request is not allowed"), {
			name: "NotAllowedError",
		});
	return {
		calls,
		written,
		clipboard: {
			write: async (items: FakeClipboardItem[]) => {
				calls.push(active ? "write:active" : "write:late");
				if (!active || !writeWorks) throw notAllowed();
				written.push(await (await items[0].items["text/plain"]).text());
			},
			writeText: async (text: string) => {
				calls.push(active ? "writeText:active" : "writeText:late");
				if (!active) throw notAllowed();
				written.push(text);
			},
		},
	};
}

function later<T>(value: T, ms = 5): Promise<T> {
	return new Promise((resolve) => setTimeout(() => resolve(value), ms));
}

describe("copyTextFromPromise", () => {
	test("starts clipboard.write before the request resolves (Safari keeps the activation)", async () => {
		const safari = safariClipboard({ writeWorks: true });
		const copying = copyTextFromPromise(
			later("https://s.example/share/tok"),
			safari.clipboard,
			FakeClipboardItem,
			null,
		);
		expect(safari.calls).toEqual(["write:active"]);
		expect(await copying).toBe("https://s.example/share/tok");
		expect(safari.written).toEqual(["https://s.example/share/tok"]);
	});

	test("Safari rejecting write() and a late writeText: blocked error carries the link", async () => {
		const safari = safariClipboard({ writeWorks: false });
		const error = await copyTextFromPromise(
			later("https://s.example/share/tok"),
			safari.clipboard,
			FakeClipboardItem,
			null,
		).catch((reason) => reason);
		expect(isClipboardBlocked(error)).toBe(true);
		expect(error).toBeInstanceOf(ClipboardBlockedError);
		expect(error.text).toBe("https://s.example/share/tok");
		expect(error.message).toBe("clipboard blocked");
		expect(safari.calls).toEqual(["write:active", "writeText:late"]);
	});

	test("falls back to writeText when write fails (Chromium/Firefox keep activation for seconds)", async () => {
		const written: string[] = [];
		const clipboard = {
			write: async () => {
				throw new Error("NotAllowedError");
			},
			writeText: async (value: string) => {
				written.push(value);
			},
		};
		expect(
			await copyTextFromPromise(Promise.resolve("url"), clipboard, FakeClipboardItem, null),
		).toBe("url");
		expect(written).toEqual(["url"]);
	});

	test("falls back to the textarea when writeText is refused too", async () => {
		const doc = fakeDocument(true);
		const clipboard = {
			write: async () => {
				throw new Error("NotAllowedError");
			},
			writeText: async () => {
				throw new Error("NotAllowedError");
			},
		};
		expect(
			await copyTextFromPromise(Promise.resolve("url"), clipboard, FakeClipboardItem, doc),
		).toBe("url");
		expect(doc.copied).toEqual(["url"]);
	});

	test("a failed request is reported as itself, not as a clipboard error", async () => {
		const safari = safariClipboard({ writeWorks: true });
		const error = await copyTextFromPromise(
			Promise.reject(new Error("HTTP 500")),
			safari.clipboard,
			FakeClipboardItem,
			null,
		).catch((reason) => reason);
		expect(error.message).toBe("HTTP 500");
		expect(isClipboardBlocked(error)).toBe(false);
	});
});

describe("copyText", () => {
	test("calls writeText synchronously inside the click", async () => {
		const safari = safariClipboard({ writeWorks: false });
		const copying = copyText("https://s.example/share/tok", {
			clipboard: safari.clipboard,
			doc: null,
		});
		expect(safari.calls).toEqual(["writeText:active"]);
		await copying;
		expect(safari.written).toEqual(["https://s.example/share/tok"]);
	});

	test("uses the textarea when there is no clipboard API", async () => {
		const doc = fakeDocument(true);
		await copyText("url", { clipboard: null, doc });
		expect(doc.copied).toEqual(["url"]);
	});

	test("rejects with ClipboardBlockedError when every path fails", async () => {
		const error = await copyText("url", {
			clipboard: {
				writeText: async () => {
					throw new Error("NotAllowedError");
				},
			},
			doc: fakeDocument(false),
		}).catch((reason) => reason);
		expect(isClipboardBlocked(error)).toBe(true);
		expect(error.text).toBe("url");
	});
});

describe("execCommandCopy", () => {
	test("copies through a temporary textarea and removes it", () => {
		const doc = fakeDocument(true);
		expect(execCommandCopy("hello", doc)).toBe(true);
		expect(doc.copied).toEqual(["hello"]);
		expect(doc.body.children).toHaveLength(0);
	});

	test("reports failure without a document", () => {
		expect(execCommandCopy("hello", null)).toBe(false);
	});
});

describe("reusablePendingLink", () => {
	const pending = { key: "30d", url: "https://s.example/share/tok" };

	test("a retry with the same expiry reuses the link minted by the blocked click", () => {
		expect(reusablePendingLink(pending, "30d")).toBe("https://s.example/share/tok");
	});

	test("a different expiry or no pending link mints a new one", () => {
		expect(reusablePendingLink(pending, "7d")).toBeNull();
		expect(reusablePendingLink(null, "30d")).toBeNull();
		expect(reusablePendingLink({ key: "30d", url: null }, "30d")).toBeNull();
	});
});

describe("selectElementText", () => {
	test("selects the element's contents", () => {
		const selected: unknown[] = [];
		const doc = {
			createRange: () => ({
				selectNodeContents: (node: unknown) => selected.push(["contents", node]),
				setStartBefore: (node: unknown) => selected.push(["start", node]),
				setEndAfter: (node: unknown) => selected.push(["end", node]),
			}),
			getSelection: () => ({
				removeAllRanges: () => selected.push("clear"),
				addRange: () => selected.push("add"),
			}),
		};
		const a = { id: "a" };
		const b = { id: "b" };
		expect(selectElementText(a, a, doc)).toBe(true);
		expect(selected).toEqual([["contents", a], "clear", "add"]);
		selected.length = 0;
		expect(selectElementText(a, b, doc)).toBe(true);
		expect(selected).toEqual([["start", a], ["end", b], "clear", "add"]);
		expect(selectElementText(null, null, doc)).toBe(false);
	});
});

function fakeDocument(execResult: boolean) {
	const copied: string[] = [];
	const children: unknown[] = [];
	let focused: { value: string } | null = null;
	const doc = {
		copied,
		activeElement: null,
		body: {
			children,
			appendChild(node: unknown) {
				children.push(node);
			},
		},
		getSelection: () => null,
		createElement() {
			const area = {
				value: "",
				style: {} as Record<string, string>,
				setAttribute() {},
				focus() {
					focused = area;
				},
				select() {},
				setSelectionRange() {},
				remove() {
					children.splice(children.indexOf(area), 1);
				},
			};
			return area;
		},
		execCommand(command: string) {
			if (command === "copy" && execResult && focused) copied.push(focused.value);
			return execResult;
		},
	};
	return doc;
}
