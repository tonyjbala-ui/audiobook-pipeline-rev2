"""Issue #335: two independent raster readings settle each declared site.

The PDF is real so the render, crop and two-psm path runs; only the Tesseract
boundary is patched, to control the readings the printed page would give.
"""

from __future__ import annotations

import copy

import pytest

from worker.prep import adjudication


def _pymupdf():
    try:
        import pymupdf
        return pymupdf
    except ImportError:
        import fitz
        return fitz


def _pdf_bytes(text="The runciman mission began in 1919", pages=1):
    pymupdf = _pymupdf()
    doc = pymupdf.open()
    for _ in range(pages):
        page = doc.new_page(width=306, height=396)
        page.insert_text((36, 72), text, fontsize=12, fontname="helv")
    data = doc.tobytes()
    doc.close()
    return data


def _patch_readings(monkeypatch, pairs):
    """Feed one (psm 3, psm 6) reading pair per distinct site, in order."""
    import pytesseract

    queue = iter(pairs)
    state = {"pair": ("", "")}
    calls = []

    def fake_image_to_string(img, lang=None, config=None):
        import re
        psm = int(re.search(r"--psm\s+(\d+)", str(config)).group(1))
        calls.append({"image": img, "lang": lang, "psm": psm})
        if psm == 3:
            state["pair"] = next(queue, ("", ""))
        return state["pair"][0 if psm == 3 else 1]

    monkeypatch.setattr(pytesseract, "image_to_string", fake_image_to_string)
    return calls


def _assert_real_render(calls, sites):
    from PIL import Image

    assert [c["psm"] for c in calls] == [3, 4] * sites
    assert all(c["lang"] == "eng" for c in calls)
    assert all(isinstance(c["image"], Image.Image) for c in calls)
    assert all(c["image"].width > 0 and c["image"].height > 0 for c in calls)


def test_agreement_with_shipped_word_confirms(monkeypatch):
    calls = _patch_readings(monkeypatch, [("runciman", "Runciman 1919")])

    result = adjudication.adjudicate(_pdf_bytes(), [{"page": 1, "word": "runciman"}])

    assert result["version"] == "0.1"
    assert result["unreadable"] == 0
    assert len(result["verdicts"]) == 1
    verdict = result["verdicts"][0]
    assert verdict["page"] == 1
    assert verdict["word"] == "runciman"
    assert verdict["readings"] == ["runciman", "Runciman 1919"]
    assert verdict["verdict"] == "confirmed"
    assert "shipped word" in verdict["reason"]
    _assert_real_render(calls, 1)


def test_agreement_against_shipped_word_contradicts(monkeypatch):
    calls = _patch_readings(monkeypatch, [("bryant 1919", "1919 bryant")])

    result = adjudication.adjudicate(_pdf_bytes(), [{"page": 1, "word": "runciman"}])

    assert result["unreadable"] == 0
    verdict = result["verdicts"][0]
    assert verdict["verdict"] == "contradicted"
    assert verdict["readings"] == ["bryant 1919", "1919 bryant"]
    assert "runciman" in verdict["reason"]
    _assert_real_render(calls, 1)


def test_agreement_with_repair_proposal_confirms(monkeypatch):
    _patch_readings(monkeypatch, [("bryant", "bryant")])

    result = adjudication.adjudicate(
        _pdf_bytes(), [{"page": 1, "word": "runciman", "proposal": "bryant"}]
    )

    verdict = result["verdicts"][0]
    assert verdict["verdict"] == "confirmed"
    assert "repair proposal" in verdict["reason"]


@pytest.mark.parametrize("pair", [("", ""), ("runciman", ""), ("", "runciman")])
def test_empty_readings_are_unknown_and_counted(monkeypatch, pair):
    calls = _patch_readings(monkeypatch, [pair])

    result = adjudication.adjudicate(_pdf_bytes(), [{"page": 1, "word": "runciman"}])

    verdict = result["verdicts"][0]
    assert verdict["verdict"] == "unknown"
    assert verdict["readings"] == [pair[0], pair[1]]
    assert "unreadable" in verdict["reason"]
    assert result["unreadable"] == 1
    _assert_real_render(calls, 1)


def test_tesseract_failure_is_unknown_and_counted(monkeypatch):
    import pytesseract

    configs = []

    def failing_image_to_string(_img, lang=None, config=None):
        configs.append(config)
        raise RuntimeError("tesseract is unavailable")

    monkeypatch.setattr(pytesseract, "image_to_string", failing_image_to_string)

    result = adjudication.adjudicate(_pdf_bytes(), [{"page": 1, "word": "runciman"}])

    verdict = result["verdicts"][0]
    assert verdict["verdict"] == "unknown"
    assert verdict["readings"] == ["", ""]
    assert result["unreadable"] == 1
    assert configs == ["--psm 3 --dpi 200", "--psm 4 --dpi 200"]


def test_disagreeing_readings_stay_unknown_without_counting_unreadable(monkeypatch):
    _patch_readings(monkeypatch, [("runciman", "bryant")])

    result = adjudication.adjudicate(_pdf_bytes(), [{"page": 1, "word": "runciman"}])

    verdict = result["verdicts"][0]
    assert verdict["verdict"] == "unknown"
    assert "disagree" in verdict["reason"]
    assert result["unreadable"] == 0


def test_each_distinct_page_word_pair_gets_two_readings(monkeypatch):
    calls = _patch_readings(monkeypatch, [("runciman", "runciman 1919"), ("bryant", "bryant")])
    sites = [
        {"page": 1, "word": "runciman"},
        {"page": 2, "word": "bryant"},
        {"page": 1, "word": "runciman"},
    ]

    result = adjudication.adjudicate(_pdf_bytes(pages=2), sites)

    assert [(v["page"], v["word"], v["verdict"]) for v in result["verdicts"]] == [
        (1, "runciman", "confirmed"),
        (2, "bryant", "confirmed"),
    ]
    assert result["unreadable"] == 0
    _assert_real_render(calls, 2)


@pytest.mark.parametrize(("offset", "expected"), [(1, "confirmed"), (0, "unknown")])
def test_page_offset_maps_logical_pages_to_pdf_pages(monkeypatch, offset, expected):
    calls = _patch_readings(monkeypatch, [("runciman", "runciman")])

    result = adjudication.adjudicate(
        _pdf_bytes(pages=2), [{"page": 3, "word": "runciman"}], page_offset=offset
    )

    assert result["verdicts"][0]["verdict"] == expected
    assert result["unreadable"] == (0 if offset else 1)
    assert len(calls) == (2 if offset else 0)


def test_apply_verdicts_reverts_only_the_contradicted_page_and_copies_inputs():
    pages = [
        {"page": 1, "text": "The bryant mission began.", "source": "ocr"},
        {"page": 2, "text": "The bryant mission began; the bryant mission ended.", "source": "ocr"},
        {"page": 3, "text": "The bryant mission rested.", "source": "ocr"},
    ]
    verdicts = [
        {"page": 1, "word": "bryant", "readings": ["bryant", "bryant"],
         "verdict": "confirmed", "reason": "both readings agree with the shipped word"},
        {"page": 2, "word": "bryant", "readings": ["runciman", "runciman"],
         "verdict": "contradicted", "reason": "agreed against the shipped word"},
        {"page": 3, "word": "bryant", "readings": ["", ""],
         "verdict": "unknown", "reason": "empty or unreadable tesseract reading"},
    ]
    proposals = [
        {"page": 2, "before": "runciman", "after": "bryant", "positions": [4], "class": "unknown"},
        {"page": 1, "before": "runciman", "after": "bryant", "class": "unknown"},
        {"page": 3, "before": "runciman", "after": "bryant", "class": "unknown"},
    ]
    before = (copy.deepcopy(pages), copy.deepcopy(verdicts), copy.deepcopy(proposals))

    new_pages, reverted = adjudication.apply_verdicts(pages, verdicts, proposals)

    assert new_pages[1]["text"] == "The runciman mission began; the bryant mission ended."
    assert new_pages[0]["text"] == pages[0]["text"]
    assert new_pages[2]["text"] == "The runciman mission rested."
    assert new_pages[1]["source"] == "ocr"
    assert new_pages is not pages
    assert all(new is not original for new, original in zip(new_pages, pages))
    assert reverted == [proposals[0], proposals[2]]
    assert reverted[0] is not proposals[0]
    assert (pages, verdicts, proposals) == before
