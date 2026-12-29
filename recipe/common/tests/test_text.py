"""Engine-neutral chunking helpers: abbreviation guard and fragment merging."""

from __future__ import annotations

from common.text import chunk_text, split_sentences


def test_split_sentences_keeps_abbreviations_and_initials():
    assert split_sentences("Mr. Jones met Dr. Smith. John A. Smith left.") == [
        "Mr. Jones met Dr. Smith.",
        "John A. Smith left.",
    ]
    assert split_sentences("One. Two! Three?") == ["One.", "Two!", "Three?"]
    assert split_sentences("He said no. Then he left.") == ["He said no.", "Then he left."]
    assert split_sentences("  ") == []


def test_chunk_text_abbreviation_does_not_force_boundary():
    text = (
        "A very long first sentence here. "
        "John A. Smith walked into the room."
    )
    chunks = chunk_text(
        text, max_chars=40, min_chunk_chars=0, hard_max_chars=40
    )
    assert chunks == [
        "A very long first sentence here.",
        "John A. Smith walked into the room.",
    ]
    assert not any(chunk.strip() == "John A." for chunk in chunks)


def test_short_trailing_fragment_merges_into_previous_chunk():
    first = ("word " * 15).strip() + "."
    text = first + " uncovered."
    chunks = chunk_text(
        text, max_chars=80, min_chunk_chars=35, hard_max_chars=120
    )
    assert chunks == [text]
    assert "uncovered." in chunks[0]


def test_short_trailing_fragment_not_merged_past_hard_max():
    first = ("word " * 15).strip() + "."
    text = first + " uncovered."
    chunks = chunk_text(
        text, max_chars=80, min_chunk_chars=35, hard_max_chars=85
    )
    assert chunks == [first, "uncovered."]


def test_default_chunk_text_keeps_max_chars_without_merging():
    text = "One two three. Four five six. Seven eight nine."
    chunks = chunk_text(text, max_chars=20)
    assert all(len(chunk) <= 20 for chunk in chunks)
    assert " ".join(chunks) == text
