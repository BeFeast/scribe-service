"""Timed transcript segments shared by every transcription provider.

A segment is a plain dict `{"start": float, "end": float, "text": str}` with an
optional `"speaker"` (provider label such as `speaker_0`). Times are seconds
from the start of the audio. Providers produce segments in different shapes:

* Whisper (Vast remote script, Groq/OpenAI `verbose_json`, local faster-whisper)
  returns sentence-sized segments without speakers.
* ElevenLabs returns individual words with times and a `speaker_id`; they are
  grouped into segments here (`segments_from_words`).

`render_timestamped_text` turns segments into the `## Transcript` body:
paragraphs that start with `[HH:MM:SS]` (and `Speaker N:` when the audio has
more than one speaker), so the markdown stays readable for people, summaries
and AI consumers while carrying the timings.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any
from unicodedata import name

__all__ = [
    "covers_text",
    "format_timestamp",
    "offset_segments",
    "render_timestamped_text",
    "replace_transcript_body",
    "segments_for_api",
    "segments_from_payload",
    "segments_from_words",
    "speaker_count",
    "words_match_segment_text",
]

_SENTENCE_END = re.compile(r"[.!?…。？！]['\"»)\]]*$")

# Word grouping (ElevenLabs words → segments).
_WORD_GAP_SECS = 1.5
_SEGMENT_SOFT_SECS = 15.0
_SEGMENT_HARD_SECS = 40.0

# Paragraph grouping for the rendered markdown.
_PARAGRAPH_GAP_SECS = 2.0
_PARAGRAPH_SOFT_SECS = 30.0
_PARAGRAPH_HARD_SECS = 60.0

_TRANSCRIPT_HEADING = "## Transcript"


def format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def segments_from_payload(raw: Any, *, offset: float = 0.0) -> list[dict] | None:
    """Normalise provider segments (Whisper `verbose_json` or our own dicts).

    Entries without numeric `start`/`end` or without text are dropped. Returns
    None when nothing usable is left, so callers can store NULL.
    """
    if not isinstance(raw, list):
        return None
    out: list[dict] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        start = _as_float(item.get("start"))
        end = _as_float(item.get("end"))
        text = str(item.get("text") or "").strip()
        if start is None or end is None or not text:
            continue
        segment: dict[str, Any] = {
            "start": round(start + offset, 2),
            "end": round(max(end, start) + offset, 2),
            "text": text,
        }
        speaker = item.get("speaker")
        if isinstance(speaker, str) and speaker:
            segment["speaker"] = speaker
        out.append(segment)
    return out or None


def offset_segments(segments: Iterable[dict], offset: float) -> list[dict]:
    return [
        {**seg, "start": round(seg["start"] + offset, 2), "end": round(seg["end"] + offset, 2)}
        for seg in segments
    ]


def _api_word(
    text: str, kind: str, start: float | None, end: float | None, offset: float
) -> dict[str, Any]:
    if start is not None and end is not None:
        end = max(end, start)
    return {
        "text": re.sub(r"\s+", " ", text).strip(),
        "type": "audio_event" if kind == "audio_event" else "word",
        "start": round(start + offset, 2) if start is not None else None,
        "end": round(end + offset, 2) if end is not None else None,
    }


def words_match_segment_text(words: Iterable[Mapping[str, Any]], segment_text: str) -> bool:
    """True when each word's ``text`` appears in ``segment_text`` in order."""
    pos = 0
    for word in words:
        text = str(word.get("text") or "")
        if not text:
            continue
        idx = segment_text.find(text, pos)
        if idx < 0:
            return False
        pos = idx + len(text)
    return True


def segments_for_api(segments: Iterable[dict], *, include_words: bool) -> list[dict]:
    """Drop stored ``words`` unless the client asked for them."""
    out: list[dict] = []
    for seg in segments:
        row = {k: v for k, v in seg.items() if k != "words"}
        if include_words and seg.get("words"):
            row["words"] = seg["words"]
        out.append(row)
    return out


def segments_from_words(
    words: Any, *, offset: float = 0.0, speaker_prefix: str = ""
) -> list[dict]:
    """Group ElevenLabs `words[]` into segments.

    `type == "spacing"` entries carry the whitespace between words; audio events
    (`[music]`) are kept as text. A new segment starts on a speaker change, a
    pause longer than 1.5 s, at a sentence end once the segment is 15 s long,
    and unconditionally at 40 s. Words without timings (the API allows null
    `start`/`end`) keep their text: they join the current segment, or the next
    timed one when none is open. Grouping runs on the chunk's own times;
    `offset` is added only to the output.
    """
    if not isinstance(words, list):
        return []
    segments: list[dict] = []
    current: dict[str, Any] | None = None
    parts: list[str] = []
    seg_words: list[dict] = []
    pending: list[str] = []  # untimed text seen before any timed word
    pending_words: list[dict] = []

    def flush() -> None:
        nonlocal current, parts, seg_words
        if current is not None:
            text = re.sub(r"\s+", " ", "".join(parts)).strip()
            if text:
                seg: dict[str, Any] = {
                    "start": round(current["start"] + offset, 2),
                    "end": round(current["end"] + offset, 2),
                    "text": text,
                }
                if current.get("speaker"):
                    seg["speaker"] = current["speaker"]
                if seg_words:
                    seg["words"] = seg_words
                segments.append(seg)
        current = None
        parts = []
        seg_words = []

    for word in words:
        if not isinstance(word, Mapping):
            continue
        kind = word.get("type") or "word"
        text = str(word.get("text") or "")
        if kind == "spacing":
            (parts if current is not None else pending).append(text or " ")
            continue
        if not text.strip():
            continue
        start = _as_float(word.get("start"))
        end = _as_float(word.get("end"))
        api_word = _api_word(text, kind, start, end, offset)
        if start is None or end is None:
            target = parts if current is not None else pending
            if kind == "audio_event" and target and not target[-1].endswith(" "):
                target.append(" ")
            target.append(text)
            (seg_words if current is not None else pending_words).append(api_word)
            continue
        raw_speaker = word.get("speaker_id")
        speaker = f"{speaker_prefix}{raw_speaker}" if isinstance(raw_speaker, str) and raw_speaker else None
        if current is not None:
            length = current["end"] - current["start"]
            last_text = "".join(parts).rstrip()
            if (
                speaker != current.get("speaker")
                or start - current["end"] > _WORD_GAP_SECS
                or length >= _SEGMENT_HARD_SECS
                or (length >= _SEGMENT_SOFT_SECS and _SENTENCE_END.search(last_text))
            ):
                flush()
        if current is None:
            current = {"start": start, "end": end, "speaker": speaker}
            if pending:
                parts.extend(pending)
                pending.clear()
            if pending_words:
                seg_words.extend(pending_words)
                pending_words.clear()
        if kind == "audio_event" and parts and not parts[-1].endswith(" "):
            parts.append(" ")
        parts.append(text)
        seg_words.append(api_word)
        current["end"] = max(current["end"], end, start)
    if current is None and segments and ("".join(pending).strip() or pending_words):
        # Trailing untimed text: attach to the last segment.
        if pending:
            segments[-1]["text"] = re.sub(
                r"\s+", " ", segments[-1]["text"] + " " + "".join(pending)
            ).strip()
            pending.clear()
        if pending_words:
            segments[-1].setdefault("words", []).extend(pending_words)
            pending_words.clear()
    flush()
    return segments


_WORD = re.compile(r"\w+", re.UNICODE)
# Use Unicode names so the check includes supplementary ideographs.
_SPACELESS_LETTER_NAMES = (
    "CJK UNIFIED IDEOGRAPH-",
    "CJK COMPATIBILITY IDEOGRAPH-",
    "IDEOGRAPHIC ITERATION MARK",
    "HIRAGANA ",
    "KATAKANA ",
    "KATAKANA-HIRAGANA ",
    "THAI ",
    "LAO ",
    "KHMER ",
    "MYANMAR ",
)


def _tokens(text: str) -> list[str]:
    return _WORD.findall(text.casefold())


def covers_text(segments: Iterable[dict], text: str) -> bool:
    """True when the segments carry exactly the words of `text`, in order
    (ignoring case and punctuation). A segment break can also fall inside a
    token in scripts without spaces. ElevenLabs puts audio-event tags in
    both `text` and `words[]`, so they take part in the comparison like any
    other word and cannot mask a missing one."""
    expected = iter(_tokens(text))
    token = next(expected, None)
    offset = 0
    for seg in segments:
        for index, part in enumerate(_tokens(seg.get("text", ""))):
            # A partial match must continue at the next segment boundary.
            if offset and index:
                return False
            if token is None or not token.startswith(part, offset):
                return False
            # Check the whole token once, when its first fragment matches.
            if not offset and part != token and not all(
                char.isalpha() and name(char, "").startswith(_SPACELESS_LETTER_NAMES)
                for char in token
            ):
                return False
            offset += len(part)
            if offset == len(token):
                token = next(expected, None)
                offset = 0
    return token is None


def speaker_count(segments: Iterable[dict] | None) -> int:
    return len({seg.get("speaker") for seg in segments or () if seg.get("speaker")})


def _speaker_names(segments: list[dict]) -> dict[str, str]:
    names: dict[str, str] = {}
    for seg in segments:
        speaker = seg.get("speaker")
        if speaker and speaker not in names:
            names[speaker] = f"Speaker {len(names) + 1}"
    return names


def render_timestamped_text(segments: list[dict]) -> str:
    """Render segments as `[HH:MM:SS] text` paragraphs (blank-line separated).

    Short segments are merged into paragraphs of about 30 s; a paragraph also
    breaks on a speaker change or a pause over 2 s. Speaker names appear only
    when the audio has more than one speaker.
    """
    if not segments:
        return ""
    names = _speaker_names(segments)
    show_speakers = len(names) > 1
    paragraphs: list[str] = []
    para_start: float | None = None
    para_end = 0.0
    para_speaker: str | None = None
    texts: list[str] = []

    def flush() -> None:
        if para_start is None or not texts:
            return
        prefix = f"[{format_timestamp(para_start)}]"
        if show_speakers and para_speaker:
            prefix += f" {names[para_speaker]}:"
        paragraphs.append(f"{prefix} {' '.join(texts)}")

    for seg in segments:
        speaker = seg.get("speaker")
        if para_start is not None:
            length = para_end - para_start
            if (
                (show_speakers and speaker != para_speaker)
                or seg["start"] - para_end > _PARAGRAPH_GAP_SECS
                or length >= _PARAGRAPH_HARD_SECS
                or (length >= _PARAGRAPH_SOFT_SECS and _SENTENCE_END.search(texts[-1]))
            ):
                flush()
                para_start, texts = None, []
        if para_start is None:
            para_start = seg["start"]
            para_speaker = speaker
        texts.append(seg["text"])
        para_end = max(para_end, seg["end"]) if texts[:-1] else seg["end"]
    flush()
    return "\n\n".join(paragraphs)


def replace_transcript_body(transcript_md: str, body: str) -> str:
    """Swap the text after `## Transcript` for `body`, keeping the header."""
    index = transcript_md.find(_TRANSCRIPT_HEADING)
    if index < 0 or not body.strip():
        return transcript_md
    head = transcript_md[: index + len(_TRANSCRIPT_HEADING)]
    return f"{head}\n\n{body.strip()}\n"
