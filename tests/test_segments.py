"""Timed segment helpers shared by the transcription providers."""
from __future__ import annotations

import pytest

from scribe.pipeline.segments import (
    covers_text,
    format_timestamp,
    render_timestamped_text,
    replace_transcript_body,
    segments_for_api,
    segments_from_payload,
    segments_from_words,
    speaker_count,
    words_match_segment_text,
)


def test_format_timestamp() -> None:
    assert format_timestamp(0) == "00:00:00"
    assert format_timestamp(65.9) == "00:01:05"
    assert format_timestamp(3 * 3600 + 7) == "03:00:07"
    assert format_timestamp(-3) == "00:00:00"


def test_segments_from_payload_normalises_and_offsets() -> None:
    raw = [
        {"id": 0, "start": 0.0, "end": 4.2, "text": " Hello there. "},
        {"start": 4.2, "end": 9.0, "text": "   "},
        {"start": "x", "end": 9.0, "text": "bad"},
        {"start": 9.0, "end": 12.3, "text": "Second.", "speaker": "speaker_1"},
    ]
    assert segments_from_payload(raw, offset=100.0) == [
        {"start": 100.0, "end": 104.2, "text": "Hello there."},
        {"start": 109.0, "end": 112.3, "text": "Second.", "speaker": "speaker_1"},
    ]
    assert segments_from_payload(None) is None
    assert segments_from_payload([]) is None
    assert segments_from_payload([{"start": 1, "end": 2, "text": ""}]) is None


def _word(text, start, end, speaker="speaker_0", kind="word"):
    return {"text": text, "start": start, "end": end, "type": kind, "speaker_id": speaker}


SP = {"text": " ", "type": "spacing", "start": 0, "end": 0}


def test_words_split_on_speaker_and_pause() -> None:
    words = [
        _word("One", 0.0, 0.3), SP, _word("two.", 0.4, 0.8),
        _word("Three", 3.0, 3.3),  # 2.2 s pause
        SP, _word("four", 3.4, 3.8),
        _word("Hi", 4.0, 4.2, "speaker_1"),
    ]
    segments = segments_from_words(words)
    assert segments == [
        {
            "start": 0.0,
            "end": 0.8,
            "text": "One two.",
            "speaker": "speaker_0",
            "words": [
                {"start": 0.0, "end": 0.3, "text": "One", "type": "word"},
                {"start": 0.4, "end": 0.8, "text": "two.", "type": "word"},
            ],
        },
        {
            "start": 3.0,
            "end": 3.8,
            "text": "Three four",
            "speaker": "speaker_0",
            "words": [
                {"start": 3.0, "end": 3.3, "text": "Three", "type": "word"},
                {"start": 3.4, "end": 3.8, "text": "four", "type": "word"},
            ],
        },
        {
            "start": 4.0,
            "end": 4.2,
            "text": "Hi",
            "speaker": "speaker_1",
            "words": [{"start": 4.0, "end": 4.2, "text": "Hi", "type": "word"}],
        },
    ]
    for seg in segments:
        assert words_match_segment_text(seg["words"], seg["text"])


def test_words_split_at_sentence_end_after_soft_limit() -> None:
    words = []
    t = 0.0
    for i in range(20):
        text = "end." if i == 16 else f"w{i}"
        words += [_word(text, t, t + 0.9), SP]
        t += 1.0
    segments = segments_from_words(words)
    assert len(segments) == 2
    assert segments[0]["text"].endswith("end.")
    assert segments[1]["start"] == 17.0


def test_words_without_speaker_have_no_speaker_key() -> None:
    words = [{"text": "Hi", "start": 0.0, "end": 0.5, "type": "word"}]
    assert segments_from_words(words, offset=10.0) == [
        {
            "start": 10.0,
            "end": 10.5,
            "text": "Hi",
            "words": [{"start": 10.0, "end": 10.5, "text": "Hi", "type": "word"}],
        }
    ]
    assert segments_from_words(None) == []


def test_render_merges_into_paragraphs_without_single_speaker_label() -> None:
    segments = [
        {"start": 0.0, "end": 5.0, "text": "A."},
        {"start": 5.0, "end": 10.0, "text": "B."},
        {"start": 15.0, "end": 20.0, "text": "C."},  # 5 s gap → new paragraph
    ]
    assert render_timestamped_text(segments) == "[00:00:00] A. B.\n\n[00:00:15] C."


def test_render_breaks_long_paragraphs_at_sentence_end() -> None:
    segments = [{"start": float(i * 10), "end": float(i * 10 + 10), "text": f"S{i}."} for i in range(7)]
    text = render_timestamped_text(segments)
    assert text.split("\n\n")[0] == "[00:00:00] S0. S1. S2."
    assert text.split("\n\n")[1].startswith("[00:00:30] S3.")


def test_render_labels_speakers_in_order_of_appearance() -> None:
    segments = [
        {"start": 0.0, "end": 2.0, "text": "Hi.", "speaker": "speaker_3"},
        {"start": 2.0, "end": 4.0, "text": "Hello.", "speaker": "speaker_0"},
        {"start": 4.0, "end": 6.0, "text": "Bye.", "speaker": "speaker_3"},
    ]
    assert render_timestamped_text(segments) == (
        "[00:00:00] Speaker 1: Hi.\n\n[00:00:02] Speaker 2: Hello.\n\n[00:00:04] Speaker 1: Bye."
    )
    assert speaker_count(segments) == 2
    assert speaker_count(None) == 0


def test_replace_transcript_body_keeps_header() -> None:
    md = "# T\n\n## Metadata\n- Duration: 1s\n\n## Transcript\n\nold text\n"
    assert replace_transcript_body(md, "[00:00:00] new") == (
        "# T\n\n## Metadata\n- Duration: 1s\n\n## Transcript\n\n[00:00:00] new\n"
    )
    assert replace_transcript_body("no heading", "x") == "no heading"
    assert replace_transcript_body(md, "  ") == md


def test_offset_changes_only_timestamps() -> None:
    words = [
        _word("A.", 0.0, 0.5), SP, _word("B.", 8.5, 9.0),  # 8 s pause
        SP, _word("C.", 9.2, 9.6, "speaker_1"),
    ]
    base = segments_from_words(words)
    shifted = segments_from_words(words, offset=120.0)
    assert len(base) == len(shifted) == 3
    for a, b in zip(base, shifted, strict=True):
        assert b["text"] == a["text"]
        assert b["start"] == round(a["start"] + 120.0, 2)
        assert b["end"] == round(a["end"] + 120.0, 2)


@pytest.mark.parametrize(
    ("offset", "start_only", "end_only", "clamped"),
    [(0.0, 0.5, 1.2, 1.3), (10.126, 10.63, 11.33, 11.43)],
)
def test_words_preserve_known_boundaries(offset, start_only, end_only, clamped) -> None:
    words = [
        _word("Hello", 0.0, 0.4), SP, _word("world", 0.5, None),
        SP, _word("again", None, 1.2), SP, _word("with", None, None),
        SP, _word("timings", 1.3, 1.25),
    ]
    segments = segments_from_words(words, offset=offset)
    assert len(segments) == 1
    assert segments[0]["text"] == "Hello world again with timings"
    assert segments[0]["words"][1:] == [
        {"text": "world", "type": "word", "start": start_only, "end": None},
        {"text": "again", "type": "word", "start": None, "end": end_only},
        {"text": "with", "type": "word", "start": None, "end": None},
        {"text": "timings", "type": "word", "start": clamped, "end": clamped},
    ]


def test_trailing_untimed_words_attach_to_last_segment() -> None:
    words = [
        _word("one", 0.0, 0.5), SP,
        {"text": "tail", "start": None, "end": None, "type": "word"}, SP,
    ]
    segments = segments_from_words(words)
    assert len(segments) == 1
    assert segments[0]["text"] == "one tail"
    assert words_match_segment_text(segments[0]["words"], segments[0]["text"])
    assert segments[0]["words"][-1]["text"] == "tail"
    assert segments[0]["words"][-1]["start"] is None


def test_untimed_words_keep_their_text() -> None:
    words = [
        {"text": "lead", "start": None, "end": None, "type": "word"}, SP,
        _word("one", 1.0, 1.2), SP,
        {"text": "middle", "start": None, "end": None, "type": "word"}, SP,
        _word("two", 1.5, 1.8),
    ]
    segments = segments_from_words(words)
    assert segments[0]["text"] == "lead one middle two"
    assert words_match_segment_text(segments[0]["words"], segments[0]["text"])
    assert segments[0]["words"][0]["start"] is None
    assert segments[0]["words"][0]["end"] is None


def test_words_match_segment_text_without_spaces_and_punctuation() -> None:
    words = [
        {"text": "你", "type": "word"},
        {"text": "好", "type": "word"},
        {"text": "！", "type": "word"},
    ]
    text = "你好！"
    assert words_match_segment_text(words, text)
    words_punct = [
        {"text": "Wait", "type": "word"},
        {"text": "—", "type": "word"},
        {"text": "go.", "type": "word"},
    ]
    assert words_match_segment_text(words_punct, "Wait—go.")
    assert not words_match_segment_text([{"text": "ab", "type": "word"}], "a b")


def test_segments_for_api_strips_words_by_default() -> None:
    stored = [{"start": 0.0, "end": 1.0, "text": "Hi", "words": [{"text": "Hi", "type": "word"}]}]
    assert segments_for_api(stored, include_words=False)[0] == {"start": 0.0, "end": 1.0, "text": "Hi"}
    assert "words" in segments_for_api(stored, include_words=True)[0]


def test_segments_from_words_invariant_on_all_fixtures() -> None:
    words = [
        _word("One", 0.0, 0.3), SP, _word("two.", 0.4, 0.8),
        _word("[music   playing]", 2.0, 5.0, kind="audio_event"),
    ]
    for seg in segments_from_words(words):
        assert words_match_segment_text(seg.get("words", []), seg["text"])


def test_covers_text() -> None:
    segs = [{"text": "a b, c"}]
    assert covers_text(segs, "A b c.")
    assert not covers_text(segs, "a b c d")
    assert not covers_text([{"text": "Please [music] leave"}], "Please never leave")
    assert covers_text([{"text": "Please [music] leave"}], "Please [music] leave")
    # Literal brackets / parenthesised events are words like any other.
    assert not covers_text([{"text": "Please leave"}], "Please [do not] leave")
    assert not covers_text([{"text": "Please leave"}], "Please (laughter) leave")
    assert not covers_text([{"text": "b a"}], "a b")
    split = [{"text": "A 你"}, {"text": "好世"}, {"text": "界 B"}]
    assert covers_text(split, "A 你好世界 B")
    assert not covers_text(split, "A 你好世界啊 B")
    assert not covers_text([{"text": "now here"}], "nowhere")
    assert not covers_text([{"text": "nowhere"}], "now here")
    assert covers_text([], "")


@pytest.mark.parametrize(("first", "second"), [("now", "here"), ("при", "вет"), ("של", "ום")])
def test_covers_text_requires_whole_words_in_spaced_scripts(first: str, second: str) -> None:
    segments = [{"text": first}, {"text": second}]
    assert not covers_text(segments, first + second)
    assert covers_text(segments, f"{first} {second}")


@pytest.mark.parametrize(("first", "second"), [("你好", "世界"), ("ภาษา", "ไทย")])
def test_covers_text_allows_splits_in_spaceless_scripts(first: str, second: str) -> None:
    assert covers_text([{"text": first}, {"text": second}], first + second)
