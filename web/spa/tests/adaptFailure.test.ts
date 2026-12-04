import { describe, expect, test } from "bun:test";
import { adaptFailure } from "../src/design-app/adapters.js";

describe("adaptFailure retry cooldown (#478)", () => {
	test("carries retry_not_before when the transcription chain is cooling down", () => {
		const row = adaptFailure({
			id: 7,
			error: "chain_exhausted: all providers skipped (tripped)",
			failed_at: "2026-12-04T10:00:00Z",
			retry_not_before: "2026-12-04T10:10:00Z",
		});
		expect(row.retry_not_before).toBe("2026-12-04T10:10:00Z");
	});

	test("defaults to null when no cooldown is reported", () => {
		const row = adaptFailure({ id: 8, failed_at: "2026-12-04T10:00:00Z" });
		expect(row.retry_not_before).toBeNull();
	});
});
