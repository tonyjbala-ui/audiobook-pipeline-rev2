"""Author-intent dictionaries (#338), digit-aware inventory (#336) and per-word
OCR confidence feeders (#339).

The word lists are the Debian packages baked into deploy/worker-prep.Dockerfile.
Tests that need list contents use tmp_path + AUDIOBOOK_DICT_DIR so they never
assume a host package; the one test that reads the shipped lists skips when the
image was built without them.
"""

import os
from pathlib import Path

import pytest

from worker.prep import dicts, ocr
from worker.prep.cleanup import DictionaryUnavailableError
from worker.prep.ocr import normalize_tesseract_language

# Distinct tokens from the baseline declared vocabulary: French and German
# quotes that the job's {"language": "en"} metadata does not declare.
BASELINE = [
    "charité", "comprendre", "pardonner", "béice", "machtpolitik",
    "unterseebooten", "zimmerstrasse", "diisseldorf", "reuter's",
]


@pytest.fixture
def dictdir(tmp_path, monkeypatch):
    """Debian-shaped word lists, so no test depends on installed packages."""
    root = tmp_path / "dicts"
    root.mkdir()
    lists = {
        "american-english-large": "the\nwar\npeace\ncolor\nrealize\nauthor\n",
        "british-english-large": "realisation\ncolour\nfavourable\n",
        "ngerman": "machtpolitik\nunterseebooten\nund\n",
        "spanish": "canción\n",
        "french": "charité\ncomprendre\npardonner\n",
    }
    for name, body in lists.items():
        (root / name).write_text(body, encoding="utf-8")
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(root))
    cache_clear = dicts._words.cache_clear
    cache_clear()
    yield root
    cache_clear()


def test_normalize_language_french_british_and_existing_tags():
    assert dicts.normalize_language("fr") == "fra"
    assert dicts.normalize_language("fr-FR") == "fra"
    assert dicts.normalize_language("FR") == "fra"
    assert dicts.normalize_language("fra") == "fra"
    assert dicts.normalize_language("eng-gb") == "eng-gb"
    assert dicts.normalize_language("en") == "eng"
    assert dicts.normalize_language("en-US") == "eng"
    assert dicts.normalize_language("en-GB") == "eng"
    assert dicts.normalize_language("de") == "deu"
    assert dicts.normalize_language("es-MX") == "spa"
    assert dicts.normalize_language("zz") == "zz"


def test_declared_languages_mixed_metadata_and_default_fallback():
    assert dicts.declared_languages({"languages": ["fr-FR", "de", "eng-gb", "en"]}) == [
        "eng", "fra", "deu", "eng-gb",
    ]
    assert dicts.declared_languages({"languages": "fra, deu, fra"}, default="fr") == ["fra", "deu"]
    assert dicts.declared_languages({"declared_languages": ["es-MX"]}) == ["eng", "spa"]
    assert dicts.declared_languages({"languages": ["xx", "fr"]}, default="zz") == ["fra"]
    assert dicts.declared_languages({}, default="en+fr") == ["eng", "fra"]
    assert dicts.declared_languages({}, default="zz") == []


def test_known_in_any_admitted_words(dictdir):
    languages = dicts.declared_languages({"languages": ["fr-FR", "de", "eng-gb"]})
    assert languages == ["eng", "fra", "deu", "eng-gb"]
    assert dicts.known_in_any("charité", languages) is True
    assert dicts.known_in_any("comprendre", languages) is True
    assert dicts.known_in_any("machtpolitik", languages) is True
    assert dicts.known_in_any("unterseebooten", languages) is True
    assert dicts.known_in_any("realisation", languages) is True
    assert dicts.known_in_any("colour", languages) is True
    assert dicts.known_in_any("favourable", languages) is True
    assert dicts.known_in_any("zimmerstrasse", languages) is False
    assert dicts.known_in_any("author's", ["eng"]) is True
    assert dicts.known_in_any("reuter's", languages) is False


def test_known_in_any_fails_closed_on_missing_list(dictdir):
    (dictdir / "american-english-large").write_text("comprendre\n", encoding="utf-8")
    dicts._words.cache_clear()
    (dictdir / "french").unlink()
    with pytest.raises(DictionaryUnavailableError, match="'fra'"):
        dicts.known_in_any("comprendre", ["eng", "fra"])


def test_site_tokens_digit_aware_with_offsets():
    text = "L736 XX1 1x 1919 736 a author's 12x"
    assert dicts.site_tokens(text) == [
        ("l736", 0), ("xx1", 5), ("1x", 9), ("1919", 12), ("736", 17),
        ("author's", 23), ("12x", 32),
    ]
    assert dicts.counted(text) == ["xx", "author's"]


def test_word_confidences_takes_minimum():
    result = {"word_conf": [
        {"word": "L736", "conf": 91.0, "bbox": (0, 0, 10, 10)},
        {"word": "l736", "conf": 42.5, "bbox": (0, 0, 10, 10)},
        {"word": "1919", "conf": 77.0, "bbox": (0, 0, 10, 10)},
        {"word": "war,", "conf": 88.0, "bbox": (0, 0, 10, 10)},
        {"word": "|", "conf": 12.0, "bbox": (0, 0, 10, 10)},
    ]}
    assert dicts.word_confidences(result) == {"l736": 42.5, "1919": 77.0, "war": 88.0}
    assert dicts.word_confidences(result["word_conf"]) == {"l736": 42.5, "1919": 77.0, "war": 88.0}
    assert dicts.word_confidences({}) == {}
    assert dicts.word_confidences([]) == {}


def test_ocr_page_word_conf_from_existing_boxes(monkeypatch):
    """word_conf is built from the same pytesseract boxes as the text; text unchanged."""
    import fitz
    import pytesseract

    data = {
        "text": ["", "L736", "1919", "|"],
        "conf": ["-1", "91", "42", "88"],
        "block_num": [0, 1, 1, 1],
        "par_num": [0, 1, 1, 1],
        "line_num": [0, 1, 1, 1],
        "word_num": [0, 1, 2, 3],
        "top": [0, 10, 10, 10],
        "left": [0, 20, 60, 90],
        "width": [0, 30, 25, 5],
        "height": [0, 12, 12, 12],
    }
    monkeypatch.setattr(pytesseract, "image_to_data", lambda *args, **kwargs: data)
    doc = fitz.open()
    page = doc.new_page()
    try:
        result = ocr.ocr_page(page, dpi=72)
    finally:
        doc.close()
    assert result["text"] == "L736 1919"
    assert result["word_conf"] == [
        {"word": "L736", "conf": 91.0, "bbox": (20, 10, 30, 12)},
        {"word": "1919", "conf": 42.0, "bbox": (60, 10, 25, 12)},
        {"word": "|", "conf": 88.0, "bbox": (90, 10, 5, 12)},
    ]
    for key in ("confidence", "words", "low_conf_words", "geom"):
        assert key in result
    assert dicts.word_confidences(result) == {"l736": 91.0, "1919": 42.0}


def test_language_signals_over_distinct_vocabulary():
    signals = dicts.language_signals(BASELINE + ["charité"])
    assert "charité" in signals["fra"]
    assert "béice" in signals["fra"]
    assert "zimmerstrasse" in signals["deu"]
    assert "diisseldorf" in signals["deu"]
    assert "spa" not in signals
    assert signals["fra"].count("charité") == 1


def test_detect_languages_baseline_confirms_french_and_german(dictdir):
    assert dicts.detect_languages(BASELINE) == ["eng", "fra", "deu"]


def test_detect_languages_english_first_even_with_unsupported_default(dictdir):
    assert dicts.detect_languages(BASELINE, default="zz") == ["eng", "fra", "deu"]


def test_detect_languages_english_only_loads_no_secondary_list(dictdir, monkeypatch):
    original = dicts._words
    calls = []

    def spy(path):
        calls.append(path)
        return original(path)

    monkeypatch.setattr(dicts, "_words", spy)
    assert dicts.detect_languages(["the", "war", "peace", "author's"]) == ["eng"]
    secondary = ("french", "ngerman", "spanish", "british-english-large")
    assert not any(path.endswith(secondary) for path in calls)


def test_detect_languages_british_affix_loads_only_british_list(dictdir, monkeypatch):
    original = dicts._words
    calls = []

    def spy(path):
        calls.append(path)
        return original(path)

    monkeypatch.setattr(dicts, "_words", spy)
    assert dicts.detect_languages(["realisation", "colour", "favourable"]) == ["eng", "eng-gb"]
    assert any(path.endswith("british-english-large") for path in calls)
    assert not any(path.endswith(("french", "ngerman", "spanish")) for path in calls)


def test_detect_languages_unions_metadata_and_deduplicates(dictdir):
    result = dicts.detect_languages(BASELINE, metadata={"languages": ["fr-FR", "eng-gb", "fra"]})
    assert result == ["eng", "fra", "eng-gb", "deu"]
    assert len(result) == len(set(result))


def test_detect_languages_fails_closed_on_missing_candidate_list(dictdir):
    (dictdir / "french").unlink()
    with pytest.raises(DictionaryUnavailableError, match="'fra'"):
        dicts.detect_languages(BASELINE)


def test_tesseract_language_spec_for_combined_read():
    normalized = normalize_tesseract_language("en+fr+de")
    assert normalized == "eng+fra+deu"
    assert all(code in dicts.TESSERACT_PACKS for code in normalized.split("+"))


def test_tesseract_packs_and_words_are_installed_in_one_apt_layer():
    """Every code's package is in the Dockerfile's apt install line, not a comment."""
    dockerfile = Path(dicts.__file__).resolve().parents[2] / "deploy" / "worker-prep.Dockerfile"
    assert dockerfile.exists(), f"missing {dockerfile}"
    text = dockerfile.read_text(encoding="utf-8")
    assert "apt-get install -y --no-install-recommends" in text
    install = text.split("apt-get install -y --no-install-recommends", 1)[1].split("&& rm -rf", 1)[0]
    for code, package in dicts.TESSERACT_PACKS.items():
        assert package in install, f"{code} -> {package} not installed by the Dockerfile"
    for code, package in dicts.PACKAGES.items():
        assert package in install, f"{code} -> {package} not installed by the Dockerfile"


@pytest.mark.skipif(
    not all(
        os.path.exists(os.path.join(dicts.dict_dir(), dicts.FILES[lang]))
        for lang in ("fra", "eng-gb", "deu")
    ),
    reason="Debian word lists not baked into this image",
)
def test_baked_in_lists_cover_baseline_words():
    dicts._words.cache_clear()
    try:
        assert "comprendre" in dicts.words("fra")
        assert "charité" in dicts.words("fra")
        assert "unterseebooten" in dicts.words("deu")
        assert "realisation" in dicts.words("eng-gb")
        assert "colour" in dicts.words("eng-gb")
        assert "favourable" in dicts.words("eng-gb")
        assert "charité" not in dicts.words("eng")
    finally:
        dicts._words.cache_clear()
