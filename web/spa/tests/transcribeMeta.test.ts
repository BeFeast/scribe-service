import { expect, test } from "bun:test";
import { adaptTranscript } from "../src/design-app/adapters.js";
import { transcribeMeta } from "../src/design-app/transcribe-meta.js";

test("transcribeMeta names provider, timestamps and speakers", () => {
	expect(transcribeMeta({ transcribe_provider: "elevenlabs", has_timestamps: true, speaker_count: 3 }))
		.toBe("elevenlabs · timestamps · 3 speakers");
	expect(transcribeMeta({ transcribe_provider: "groq", has_timestamps: true, speaker_count: 0 }))
		.toBe("groq · timestamps");
	expect(transcribeMeta({ transcribe_provider: "vast", has_timestamps: false, speaker_count: 1 })).toBe("vast");
	expect(transcribeMeta({})).toBe("");
	expect(transcribeMeta(null)).toBe("");
});

test("adaptTranscript keeps transcription provenance fields", () => {
	const t = adaptTranscript({
		id: 1, video_id: "v", title: "t", created_at: "2026-12-02T00:00:00Z",
		transcribe_provider: "elevenlabs", has_timestamps: true, speaker_count: 2,
	});
	expect(t.transcribe_provider).toBe("elevenlabs");
	expect(t.has_timestamps).toBe(true);
	expect(t.speaker_count).toBe(2);
	const legacy = adaptTranscript({ id: 2, video_id: "v", title: "t", created_at: "2026-12-02T00:00:00Z" });
	expect(legacy.transcribe_provider).toBeNull();
	expect(legacy.has_timestamps).toBe(false);
});
