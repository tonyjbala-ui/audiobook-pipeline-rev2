"""Issue #318: normalize job metadata language tags at the Tesseract boundary.

Job/EPUB metadata carries ISO 639-1 / BCP-47 tags ("en", "en-US"), while
Tesseract loads 3-letter traineddata files ("eng.traineddata"). OCR must
normalize those tags before calling pytesseract, and dictionary lookup must
accept both forms without failing closed.
"""

from __future__ import annotations

import pytest

from worker.prep import dicts
from worker.prep.ocr import normalize_tesseract_language


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("en", "eng"),
        ("EN", "eng"),
        ("en-US", "eng"),
        ("en_GB", "eng"),
        ("de", "deu"),
        ("de-DE", "deu"),
        ("fr", "fra"),
        ("fr-CA", "fra"),
        ("es", "spa"),
        ("es-MX", "spa"),
        ("it", "ita"),
        ("pt", "por"),
        ("pt-BR", "por"),
        ("en+fr", "eng+fra"),
        ("EN_US+de-DE", "eng+deu"),
        ("eng", "eng"),
        ("eng+fra", "eng+fra"),
        ("chi_sim", "chi_sim"),
        ("  ENG  ", "eng"),
        ("", "eng"),
        ("   ", "eng"),
        (None, "eng"),
    ],
)
def test_normalize_tesseract_language(language, expected):
    assert normalize_tesseract_language(language) == expected


def _fake_image_data():
    return {
        "text": ["The", "campaign", "opened", "in", "spring", ""],
        "conf": ["95", "94", "93", "96", "92", "-1"],
        "block_num": [1, 1, 1, 1, 1, 1],
        "par_num": [1, 1, 1, 1, 1, 1],
        "line_num": [1, 1, 1, 1, 1, 1],
        "word_num": [1, 2, 3, 4, 5, 6],
        "top": [100, 100, 100, 100, 100, 100],
        "left": [72, 100, 150, 220, 250, 300],
        "width": [20, 40, 50, 20, 40, 0],
        "height": [12, 12, 12, 12, 12, 0],
    }


class _FakePixmap:
    def tobytes(self, _fmt):
        from PIL import Image

        img = Image.new("RGB", (32, 32), "white")
        import io

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()


class _FakePage:
    number = 0

    def get_pixmap(self, **_kwargs):
        return _FakePixmap()


@pytest.mark.parametrize("language", ["en", "EN", "en-US", "en_GB", "eng", ""])
def test_ocr_page_passes_normalized_lang_to_tesseract(monkeypatch, language):
    import pytesseract

    from worker.prep.ocr import ocr_page

    langs = []

    def fake_image_to_data(_img, lang=None, config=None, output_type=None):
        langs.append(lang)
        assert output_type == pytesseract.Output.DICT
        return _fake_image_data()

    monkeypatch.setattr(pytesseract, "image_to_data", fake_image_to_data)
    result = ocr_page(_FakePage(), language=language)
    assert "campaign" in result["text"]
    assert langs == ["eng"]


def test_ocr_pages_passes_normalized_lang_to_tesseract(monkeypatch):
    import pytesseract

    from worker.prep.ocr import ocr_pages

    langs = []

    def fake_image_to_data(_img, lang=None, config=None, output_type=None):
        langs.append(lang)
        return _fake_image_data()

    monkeypatch.setattr(pytesseract, "image_to_data", fake_image_to_data)

    class _Doc:
        def __len__(self):
            return 2

        def __getitem__(self, i):
            page = _FakePage()
            page.number = i
            return page

    results = ocr_pages(_Doc(), language="en-US")
    assert set(results) == {0, 1}
    assert langs == ["eng", "eng"]


def test_prep_job_with_iso_639_1_language_uses_eng_traineddata(monkeypatch):
    """A scanned-page prep job with metadata.language='en' OCRs with lang='eng'
    and passes the shared dictionary check, never requesting en.traineddata."""
    import fitz
    import pytesseract

    from worker.prep.pdf_parser import parse_pdf

    src = fitz.open()
    page = src.new_page(width=612, height=792)
    page.insert_text((72, 100), "The campaign opened in the spring of nineteen forty.", fontsize=12,
                     fontname="helv")
    pix = src[0].get_pixmap(dpi=300)
    src.close()

    out = fitz.open()
    p = out.new_page(width=612, height=792)
    p.insert_image(p.rect, stream=pix.tobytes("png"))
    data = out.tobytes()
    out.close()

    langs = []
    real_image_to_data = pytesseract.image_to_data

    def spy_image_to_data(img, lang=None, config=None, output_type=None):
        langs.append(lang)
        return real_image_to_data(img, lang=lang, output_type=output_type)

    monkeypatch.setattr(pytesseract, "image_to_data", spy_image_to_data)
    doc = parse_pdf(data, use_ocr=True, language="en")
    assert langs == ["eng"], f"Tesseract must receive 'eng', got {langs}"
    assert doc["ocr_count"] == 1
    assert "campaign" in doc["pages"][0]["text"]
    quality = doc["pages"][0]["ocr_quality"]
    assert quality["passed"], f"OCR quality gate failed: {quality['reasons']}"
    assert quality["dict_share"] >= 0.9


def test_dictionary_share_accepts_iso_639_1_bcp_47_and_3_letter_codes(tmp_path, monkeypatch):
    """dicts.share must give the same result for 'en', 'en-US' and 'eng' —
    the dictionary check must never silently degrade on metadata tags (#318)."""
    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    (dictdir / "american-english-large").write_text("the\ncampaign\nopened\n", encoding="utf-8")
    (dictdir / "ngerman").write_text("der\nfeldzug\n", encoding="utf-8")
    (dictdir / "spanish").write_text("la\ncampana\n", encoding="utf-8")
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))
    dicts._words.cache_clear()
    try:
        text = "The campaign opened"
        for code in ("eng", "en", "EN", "en-US", "en_GB"):
            assert dicts.share(text, code) == 1.0, f"degraded dictionary lookup for {code!r}"
        assert dicts.share("der feldzug", "de") == dicts.share("der feldzug", "deu") == 1.0
        assert dicts.share("la campana", "es-MX") == dicts.share("la campana", "spa") == 1.0
    finally:
        dicts._words.cache_clear()
