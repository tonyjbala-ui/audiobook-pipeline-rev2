"""Issues #336/#340: the full digit-aware class-tagged declared inventory."""

import re

import pytest

from worker.prep import dicts, inventory


_SITE_RE = re.compile(r"[^\W_]+", re.UNICODE)

_LANG_WORDS = {
    "eng": {"the", "war", "colour", "runciman"},
    "deu": {"krieg", "frieden"},
}


def _patch_dicts(monkeypatch, lang_words=None):
    """Fix the word-list module's contract so the inventory is deterministic."""
    words = lang_words if lang_words is not None else _LANG_WORDS

    def site_tokens(text):
        return [(m.group(0), m.start()) for m in _SITE_RE.finditer(text)]

    def known_in_any(token, languages):
        return any(token.lower() in words.get(lang, set()) for lang in languages)

    def word_confidences(entries):
        return {
            str(entry.get("text") or "").lower(): entry.get("conf")
            for entry in entries
            if isinstance(entry, dict)
        }

    monkeypatch.setattr(dicts, "site_tokens", site_tokens, raising=False)
    monkeypatch.setattr(dicts, "known_in_any", known_in_any, raising=False)
    monkeypatch.setattr(dicts, "word_confidences", word_confidences, raising=False)


def test_digit_mixed_sites_are_persisted_with_every_position(monkeypatch):
    _patch_dicts(monkeypatch)
    pages = [{"page": 7, "text": "the IQI4 war IQI4 XX1 1919"}]
    result = inventory.declared_inventory(pages, ["eng"])

    assert result["version"] == "0.1"
    assert result["languages"] == ["eng"]
    sites = {s["word"]: s for s in inventory.inventory_sites(result)}
    assert {"iqi4", "xx1", "1919"} <= set(sites)
    assert sites["iqi4"]["positions"] == [4, 13]
    assert sites["iqi4"]["count"] == 2
    assert sites["iqi4"]["class"] == "digit_letter"
    assert sites["xx1"]["positions"] == [18]
    assert sites["1919"]["positions"] == [22]
    assert all(s["status"] == "declared" for s in sites.values())
    assert "war" not in sites


def test_author_words_in_any_declared_language_are_not_sites(monkeypatch):
    _patch_dicts(monkeypatch)
    pages = [{"page": 3, "text": "war colour krieg Runciman zzzz"}]

    protected = inventory.declared_inventory(pages, ["eng", "deu"])
    assert [s["word"] for s in inventory.inventory_sites(protected)] == ["zzzz"]

    english_only = inventory.declared_inventory(pages, ["eng"])
    words = [s["word"] for s in inventory.inventory_sites(english_only)]
    assert "krieg" in words
    assert "colour" not in words
    assert "runciman" not in words


def test_per_word_confidence_propagates_and_is_optional(monkeypatch):
    _patch_dicts(monkeypatch)
    pages = [{"page": 4, "text": "the IQI4 zzzz"}]
    word_conf = {
        4: [
            {"text": "IQI4", "conf": 42.0},
            {"text": "zzzz", "conf": 91},
        ]
    }
    sites = {s["word"]: s for s in inventory.declared_inventory(pages, ["eng"], word_conf)["sites"]}
    assert sites["iqi4"]["confidence"] == 42.0
    assert sites["zzzz"]["confidence"] == 91.0

    without = inventory.declared_inventory(pages, ["eng"])["sites"]
    assert all(s["confidence"] is None for s in without)


@pytest.mark.parametrize("page_text", ["", "the war", "   "])
def test_empty_or_clean_page_declares_nothing(monkeypatch, page_text):
    _patch_dicts(monkeypatch)
    result = inventory.declared_inventory([{"page": 1, "text": page_text}], ["eng"])
    assert inventory.inventory_sites(result) == []
