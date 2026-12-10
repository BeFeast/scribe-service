import { describe, expect, test } from "bun:test";

import { adaptTranscript, sourceHref, sourceLinkText } from "../src/design-app/adapters.js";

// #526: the detail page links to the backend's source_url, never to a
// youtu.be URL built from video_id (wrong for uploads, Vimeo, X ...).
describe("transcript source link (#526)", () => {
	test("strips scheme and www from the source URL", () => {
		expect(sourceLinkText("https://www.youtube.com/watch?v=G-oNWyXiNOg")).toBe(
			"youtube.com/watch?v=G-oNWyXiNOg",
		);
		expect(sourceLinkText("https://vimeo.com/76979871/")).toBe("vimeo.com/76979871");
	});

	test("empty for a transcript without a source URL", () => {
		expect(sourceLinkText(null)).toBe("");
	});

	test("adaptTranscript keeps a null source_url for uploads", () => {
		const adapted = adaptTranscript({
			id: 847,
			video_id: "upload:a9fc9cf24b159490",
			title: "upload",
			summary_md: "# s",
			transcript_md: "t",
			source_url: null,
		});
		expect(adapted.source_url).toBeNull();
		expect(adapted.video_id).toBe("upload:a9fc9cf24b159490");
	});

	test("only http(s) URLs become a link target", () => {
		expect(sourceHref("https://vimeo.com/1")).toBe("https://vimeo.com/1");
		expect(sourceHref("javascript:alert(1)")).toBeNull();
		expect(sourceHref("upload:file.opus")).toBeNull();
		expect(sourceHref(null)).toBeNull();
	});
});
