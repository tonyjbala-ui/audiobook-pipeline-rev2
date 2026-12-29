"""#352 generation half: candidates from inventory and best-effort LLM lexicon."""

from __future__ import annotations

from worker.common.llm_client import LLMSettings
from worker.prep.pronunciation_lexicon import (
    GENERATED_LEXICON_FILENAME,
    build_lexicon_prompt,
    generate_pronunciation_lexicon,
    select_pronunciation_candidates,
)


INVENTORY = {
    "version": "0.1",
    "languages": ["eng"],
    "sites": [
        {"page": 2, "word": "sidhe", "count": 2, "positions": [1, 9], "class": "unknown"},
        {"page": 5, "word": "sidhe", "count": 1, "positions": [3], "class": "unknown"},
        {"page": 3, "word": "inishark", "count": 1, "positions": [4], "class": "unknown"},
        {"page": 4, "word": "1919", "count": 1, "positions": [0], "class": "digit_letter"},
    ],
}


def _fake_client(reply, *, configured=True):
    class FakeClient:
        settings = LLMSettings(
            base_url="http://llm.test/v1" if configured else "",
            model="fake-model",
        )

        def __init__(self):
            self.calls = []

        def chat_json(self, *, system, user, temperature=None, max_tokens=None):
            self.calls.append({"system": system, "user": user})
            if isinstance(reply, Exception):
                raise reply
            return reply

    return FakeClient()


def test_candidates_come_from_declared_inventory_only():
    candidates = select_pronunciation_candidates(INVENTORY)
    assert [c["word"] for c in candidates] == ["inishark", "sidhe"]
    sidhe = next(c for c in candidates if c["word"] == "sidhe")
    assert sidhe["count"] == 3
    assert sidhe["pages"] == [2, 5]
    # Digit-bearing inventory sites are not pronunciation candidates.
    assert "1919" not in {c["word"] for c in candidates}
    # Empty/absent inventory is the normal no-candidate path, no scan implied.
    assert select_pronunciation_candidates(None) == []
    assert select_pronunciation_candidates({"sites": []}) == []


def test_generation_with_mocked_llm_uses_candidates_and_book_context():
    client = _fake_client({
        "entries": [
            {
                "grapheme": "Sidhe",
                "alias": "Shee",
                "phoneme": "SH IY1",
                "alphabet": "cmu",
            },
            {
                "grapheme": "Mordor",
                "phoneme": "M AO1 R D AO0 R",
                "alphabet": "cmu",
            },
        ]
    })
    artifact = generate_pronunciation_lexicon(
        inventory=INVENTORY,
        title="The Sidhe Road",
        author="A. Author",
        language="en",
        context={
            "subject_summary": "A folk tale in Inishark.",
            "author_tone": "Measured and wry.",
        },
        llm_client=client,
    )
    assert GENERATED_LEXICON_FILENAME == "generated-lexicon.json"
    assert len(client.calls) == 1
    user_prompt = client.calls[0]["user"]
    assert "The Sidhe Road" in user_prompt
    assert "A. Author" in user_prompt
    assert "A folk tale in Inishark." in user_prompt
    assert "sidhe" in user_prompt and "inishark" in user_prompt
    assert "Mordor" not in user_prompt
    # Only the inventory candidate survives; the invented grapheme is reported.
    assert artifact["entries"] == [{
        "grapheme": "sidhe",
        "alias": "Shee",
        "phoneme": "SH IY1",
        "alphabet": "cmu",
        "case_sensitive": False,
    }]
    assert artifact["report"][0]["code"] == "not_candidate"
    assert artifact["generator"]["candidate_count"] == 2
    assert artifact["generator"]["llm_calls"] == 1
    assert artifact["generator"]["prompt_chars"] > 0
    assert artifact["generator"]["model"] == "fake-model"


def test_generation_drops_conflicting_and_incomplete_entries_with_report():
    client = _fake_client({
        "entries": [
            {"grapheme": "sidhe", "phoneme": "SH IY1", "alphabet": "cmu"},
            {"grapheme": "sidhe", "phoneme": "S IH1 D", "alphabet": "cmu"},
            {"grapheme": "inishark", "alias": ""},
        ]
    })
    artifact = generate_pronunciation_lexicon(
        inventory=INVENTORY,
        title="T", author="A", language="en", llm_client=client,
    )
    assert artifact["entries"] == []
    codes = {entry["code"] for entry in artifact["report"]}
    assert {"conflict", "missing_reading"} <= codes


def test_generation_skips_with_report_when_llm_unavailable():
    for client in (
        None,
        _fake_client({"entries": []}, configured=False),
    ):
        artifact = generate_pronunciation_lexicon(
            inventory=INVENTORY,
            title="T", author="A", language="en", llm_client=client,
        )
        assert artifact["entries"] == []
        assert artifact["report"][0]["code"] == "llm_unavailable"
        assert artifact["generator"]["llm_calls"] == 0


def test_generation_skips_with_report_on_llm_error():
    client = _fake_client(RuntimeError("endpoint down"))
    artifact = generate_pronunciation_lexicon(
        inventory=INVENTORY,
        title="T", author="A", language="en", llm_client=client,
    )
    assert artifact["entries"] == []
    assert artifact["report"][0]["code"] == "llm_error"
    assert "endpoint down" in artifact["report"][0]["message"]


def test_generation_invalid_reply_is_reported_not_raised():
    client = _fake_client({"not_entries": []})
    artifact = generate_pronunciation_lexicon(
        inventory=INVENTORY,
        title="T", author="A", language="en", llm_client=client,
    )
    assert artifact["entries"] == []
    assert artifact["report"][0]["code"] == "invalid_llm_reply"


def test_build_prompt_lists_only_the_given_candidates():
    prompt = build_lexicon_prompt(
        title="T", author="A", language="en",
        candidates=[{"word": "sidhe", "count": 2, "pages": [2], "classes": ["unknown"]}],
    )
    assert "- sidhe" in prompt
    assert "inishark" not in prompt
