// One-line description of how a transcript was produced, for the detail
// meta rows: provider, whether timestamps are stored, speaker count.
// Returns "" when the backend sent nothing (legacy rows).
export function transcribeMeta(t) {
	if (!t) return "";
	const parts = [];
	if (t.transcribe_provider) parts.push(t.transcribe_provider);
	if (t.has_timestamps) parts.push("timestamps");
	if (Number(t.speaker_count) > 1) parts.push(`${t.speaker_count} speakers`);
	return parts.join(" · ");
}
