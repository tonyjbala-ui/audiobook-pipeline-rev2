"""Duration-vs-word-count QC gate tests (#366), synthetic/mocked only."""

from __future__ import annotations

import pytest

from common.annotation import compose_tts_text
from common.lexicon import apply_pronunciation
from common.qc import (
    DEFAULT_MAX_WPM,
    DEFAULT_MIN_WPM,
    SHORT_CHAPTER_MAX_WORDS,
    WpmBand,
    WpmBandError,
    chapter_word_count,
    count_words,
    evaluate_duration_gate,
    load_wpm_band,
)


def _entry(chapter: int, words: int | None, duration: float | None, title: str | None = None):
    return {
        "chapter": chapter,
        "title": title or f"Chapter {chapter}",
        "word_count": words,
        "duration_seconds": duration,
    }


def test_default_band_and_normal_fixture_passes_with_report_fields():
    band = load_wpm_band({})
    assert band == WpmBand(DEFAULT_MIN_WPM, DEFAULT_MAX_WPM)
    assert (band.min_wpm, band.max_wpm) == (90.0, 220.0)

    gate = evaluate_duration_gate(
        [
            _entry(1, 200, 80.0, "One"),   # 150 WPM
            _entry(2, 300, 120.0, "Two"),  # 150 WPM
        ],
        whole_book_duration=200.0,        # 500 words / 200s = 150 WPM
        band=band,
    )
    assert gate["passed"] is True
    assert gate["reason"] is None
    assert gate["failures"] == []
    assert gate["band"] == {"min_wpm": 90.0, "max_wpm": 220.0}
    assert gate["short_chapter_max_words"] == SHORT_CHAPTER_MAX_WORDS

    assert len(gate["chapters"]) == 2
    for chapter in gate["chapters"]:
        assert chapter["passed"] is True
        assert chapter["reason"] is None
        assert chapter["word_count"] in (200, 300)
        assert chapter["duration_seconds"] in (80.0, 120.0)
        assert chapter["wpm"] == 150.0
        assert chapter["min_wpm"] == 90.0
        assert chapter["max_wpm"] == 220.0
        assert chapter["short_chapter_exempt"] is False

    whole = gate["whole_book"]
    assert whole["word_count"] == 500
    assert whole["duration_seconds"] == 200.0
    assert whole["wpm"] == 150.0
    assert whole["min_wpm"] == 90.0
    assert whole["max_wpm"] == 220.0
    assert whole["passed"] is True
    assert whole["reason"] is None


def test_truncated_field_fixture_fails_at_about_860_wpm():
    # Snow-Shoe Thompson job 94bb0371: 11,786 words in 13m43s (823 s).
    words = chapter_word_count({"segments": [{"id": "seg-000", "text": "word " * 11786}]})
    assert words == 11786
    gate = evaluate_duration_gate(
        [_entry(1, words, 823.0, "Snow-Shoe Thompson")],
        whole_book_duration=823.0,
        band=WpmBand(),
    )
    assert gate["passed"] is False
    assert gate["chapters"][0]["passed"] is False
    assert gate["chapters"][0]["wpm"] == pytest.approx(859.25, abs=0.05)
    assert "above max 220" in gate["chapters"][0]["reason"]
    assert gate["whole_book"]["passed"] is False
    assert gate["whole_book"]["word_count"] == 11786
    assert gate["whole_book"]["duration_seconds"] == 823.0
    assert gate["whole_book"]["wpm"] == pytest.approx(859.25, abs=0.05)
    assert "whole book" in gate["reason"]


def test_normal_field_size_fixture_passes():
    words = 11786
    duration = words * 60.0 / 150.0  # 4714.4 s at 150 WPM
    gate = evaluate_duration_gate(
        [_entry(1, words, duration, "Snow-Shoe Thompson")],
        whole_book_duration=duration,
        band=None,
    )
    assert gate["passed"] is True
    assert gate["chapters"][0]["wpm"] == pytest.approx(150.0)
    assert gate["whole_book"]["wpm"] == pytest.approx(150.0)


@pytest.mark.parametrize(
    ("words", "duration", "expected_pass"),
    [
        (90, 60.0, True),    # exactly min WPM (inclusive)
        (89, 60.0, False),   # just below min
        (220, 60.0, True),   # exactly max WPM (inclusive)
        (221, 60.0, False),  # just above max
    ],
)
def test_band_edges_are_inclusive(words, duration, expected_pass):
    gate = evaluate_duration_gate(
        [_entry(1, words, duration)],
        whole_book_duration=duration,
        band=WpmBand(90.0, 220.0),
    )
    assert gate["chapters"][0]["passed"] is expected_pass
    assert gate["whole_book"]["passed"] is expected_pass
    assert gate["passed"] is expected_pass
    if not expected_pass:
        assert gate["chapters"][0]["reason"] is not None
        assert gate["reason"] is not None


def test_per_chapter_failure_fails_job_even_when_whole_book_passes():
    gate = evaluate_duration_gate(
        [
            _entry(1, 100, 24.0),  # 250 WPM: too fast, fails
            _entry(2, 100, 50.0),  # 120 WPM: passes
        ],
        whole_book_duration=74.0,  # 200 words / 74s = 162.2 WPM: passes
        band=WpmBand(),
    )
    assert gate["chapters"][0]["passed"] is False
    assert gate["chapters"][1]["passed"] is True
    assert gate["whole_book"]["passed"] is True
    assert gate["passed"] is False
    assert any("chapter 1" in failure for failure in gate["failures"])
    assert not any("whole book" in failure for failure in gate["failures"])


def test_whole_book_failure_fails_job_even_when_every_chapter_passes():
    gate = evaluate_duration_gate(
        [
            _entry(1, 100, 40.0),  # 150 WPM: passes
            _entry(2, 100, 40.0),  # 150 WPM: passes
        ],
        whole_book_duration=20.0,  # 200 words / 20s = 600 WPM: truncated full.wav
        band=WpmBand(),
    )
    assert all(chapter["passed"] for chapter in gate["chapters"])
    assert gate["whole_book"]["passed"] is False
    assert "whole book" in gate["whole_book"]["reason"]
    assert gate["passed"] is False
    assert any("whole book" in failure for failure in gate["failures"])


@pytest.mark.parametrize(
    ("words", "duration", "reason_part"),
    [
        (0, 60.0, "no narrated words"),
        (None, 60.0, "missing or invalid"),
        (100, 0.0, "zero or negative"),
        (100, -5.0, "zero or negative"),
        (100, None, "missing or non-finite"),
        (100, float("nan"), "missing or non-finite"),
        (100, float("inf"), "missing or non-finite"),
    ],
)
def test_zero_or_missing_inputs_fail_closed_without_raising(words, duration, reason_part):
    gate = evaluate_duration_gate(
        [_entry(1, words, duration)],
        whole_book_duration=60.0,
        band=WpmBand(),
    )
    chapter = gate["chapters"][0]
    assert gate["passed"] is False
    assert chapter["passed"] is False
    assert chapter["reason"] is not None
    assert reason_part in chapter["reason"]
    if duration in (None, 0.0, -5.0) or (isinstance(duration, float) and not duration == duration):
        assert chapter["wpm"] is None


def test_missing_whole_book_duration_fails_closed():
    gate = evaluate_duration_gate(
        [_entry(1, 100, 40.0)],
        whole_book_duration=None,
        band=WpmBand(),
    )
    assert gate["chapters"][0]["passed"] is True
    assert gate["whole_book"]["passed"] is False
    assert gate["whole_book"]["wpm"] is None
    assert "whole book" in gate["whole_book"]["reason"]
    assert gate["passed"] is False


def test_short_chapter_lower_bound_exempt_but_upper_bound_and_whole_book_apply():
    # Title-only chapter: 2 words in 4s (room tone dominates) = 30 WPM.
    gate = evaluate_duration_gate(
        [
            _entry(1, 2, 4.0, "Title"),
            _entry(2, 150, 60.0, "Body"),
        ],
        whole_book_duration=64.0,  # 152 words / 64s = 142.5 WPM
        band=WpmBand(),
    )
    assert gate["passed"] is True
    short = gate["chapters"][0]
    assert short["short_chapter_exempt"] is True
    assert short["passed"] is True
    assert "lower bound" in short["note"]
    assert gate["whole_book"]["passed"] is True

    # Truncating even the short chapter is still caught by the upper bound.
    truncated = evaluate_duration_gate(
        [_entry(1, 2, 0.1, "Title")],
        whole_book_duration=0.1,
        band=WpmBand(),
    )
    assert truncated["chapters"][0]["short_chapter_exempt"] is True
    assert truncated["chapters"][0]["passed"] is False
    assert "above max" in truncated["chapters"][0]["reason"]
    assert truncated["passed"] is False

    # A book made only of short chapters still goes through the whole-book gate.
    short_only = evaluate_duration_gate(
        [_entry(1, 4, 10.0, "Title")],  # chapter exempt lower (24 WPM)
        whole_book_duration=10.0,       # whole book 24 WPM < 90 -> fails
        band=WpmBand(),
    )
    assert short_only["chapters"][0]["passed"] is True
    assert short_only["whole_book"]["passed"] is False
    assert "below min" in short_only["whole_book"]["reason"]
    assert short_only["passed"] is False


def test_clean_word_count_ignores_pronunciation_and_annotation_text():
    clean = "The sidhe crossed the glen."
    chapter = {"segments": [{"id": "seg-000", "text": clean}]}
    assert chapter_word_count(chapter) == 5

    component = {
        "entries": [
            {
                "grapheme": "sidhe",
                "reading_kind": "phoneme",
                "reading": "SH IY",
                "renderer": "bracket_tokens",
                "occurrences": [
                    {"segment_id": "seg-000", "char_start": 4, "char_end": 9}
                ],
            }
        ]
    }
    rendered = apply_pronunciation(clean, component, "seg-000")
    assert "[SH][IY]" in rendered
    assert count_words(rendered) == 6, "phoneme tokens would inflate the count"

    annotated = compose_tts_text(
        clean,
        {"tags": [{"tag": "[breath]", "after_word_index": 1}]},
    )
    assert "[breath]" in annotated
    assert count_words(annotated) == 6, "an inline tag would inflate the count"

    # The gate counts clean script text, never either performance-layer form.
    assert chapter_word_count(chapter) == 5


def test_manifest_without_wpm_band_uses_default_and_section_without_key_is_fine():
    assert load_wpm_band(None) == WpmBand(DEFAULT_MIN_WPM, DEFAULT_MAX_WPM)
    assert load_wpm_band({"qc": {"other": 1}}) == WpmBand(DEFAULT_MIN_WPM, DEFAULT_MAX_WPM)


@pytest.mark.parametrize(
    "config",
    [
        {"min_wpm": 0, "max_wpm": 220},
        {"min_wpm": -1, "max_wpm": 220},
        {"min_wpm": 90, "max_wpm": 0},
        {"min_wpm": 220, "max_wpm": 90},
        {"min_wpm": 90, "max_wpm": 90},
        {"min_wpm": "90", "max_wpm": 220},
        {"min_wpm": True, "max_wpm": 220},
        {"min_wpm": float("nan"), "max_wpm": 220},
        {"min_wpm": float("inf"), "max_wpm": 220},
        {"min_wpm": 90},
        {"max_wpm": 220},
        None,
        [90, 220],
    ],
)
def test_invalid_band_config_fails_loud(config):
    with pytest.raises(WpmBandError):
        load_wpm_band({"qc": {"wpm_band": config}})


def test_invalid_qc_section_and_manifest_types_fail_loud():
    with pytest.raises(WpmBandError):
        load_wpm_band({"qc": "not-a-map"})
    with pytest.raises(WpmBandError):
        load_wpm_band(["not-a-map"])


def test_per_recipe_band_override_changes_verdict():
    # 100 words in 30 s = 200 WPM: inside default 90-220, outside 90-180.
    fast = [_entry(1, 100, 30.0)]
    default_gate = evaluate_duration_gate(fast, 30.0, load_wpm_band({}))
    tight_band = load_wpm_band({"qc": {"wpm_band": {"min_wpm": 90, "max_wpm": 180}}})
    tight_gate = evaluate_duration_gate(fast, 30.0, tight_band)
    assert default_gate["passed"] is True
    assert tight_gate["passed"] is False
    assert tight_gate["band"] == {"min_wpm": 90.0, "max_wpm": 180.0}
    assert tight_gate["chapters"][0]["max_wpm"] == 180.0

    # 60 words in 60 s = 60 WPM: outside default, inside a slower recipe band.
    slow = [_entry(1, 60, 60.0)]
    assert evaluate_duration_gate(slow, 60.0, load_wpm_band({}))["passed"] is False
    slow_band = load_wpm_band({"qc": {"wpm_band": {"min_wpm": 50, "max_wpm": 100}}})
    assert evaluate_duration_gate(slow, 60.0, slow_band)["passed"] is True
