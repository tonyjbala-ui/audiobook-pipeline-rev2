"""Issue #339: site-batched stage 3 inference with shape and confidence routers.

Covers the production shape from #77: retained instances, paragraph context,
both deterministic routers, one batched call, position-based apply, the
existing verify judge, and the no-client fail-open path.
"""

from __future__ import annotations

import pytest

from worker.prep import dicts
from worker.prep.ocr_cleanup import OcrQualitySettings
from worker.prep.site_cleanup import (
    CONFIDENCE_FLOOR,
    CONTEXT_LINES,
    apply_proposals,
    cleanup_sites,
    enumerate_sites,
    route_sites,
    run_site_cleanup,
)

DICT_WORDS = """
chapter one the quick brown fox jumps over lazy dog and a of in to was were
other men waited quiet hall second line carries normal author words here third
paragraph stays clean enough fourth too fifth likewise sixth again last page
keeps ordinary once more no germany as fight did not wait during war years
before per cent print printed book books text lines line pages remains plight
was on at for with from but they watched peace
""".split()

SITE_KEYS = {"site_id", "page", "line", "start", "end", "word", "class", "context", "confidence"}


@pytest.fixture(autouse=True)
def _fixture_dictionary(tmp_path, monkeypatch):
    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    (dictdir / "american-english-large").write_text(
        "\n".join(sorted(set(DICT_WORDS))) + "\n", encoding="utf-8"
    )
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))
    dicts._words.cache_clear()
    yield
    dicts._words.cache_clear()


class _LLM:
    def __init__(self, reply=None):
        self.reply = reply
        self.calls = []

    def chat_json(self, *, system, user, temperature, max_tokens=None):
        self.calls.append({"system": system, "user": user, "temperature": temperature, "max_tokens": max_tokens})
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _site(word, *, page=1, site_id="p1-l0-0-2", confidence=None, cls="digit_letter", context=None):
    return {
        "site_id": site_id,
        "page": page,
        "line": 0,
        "start": 0,
        "end": len(word),
        "word": word,
        "class": cls,
        "context": context if context is not None else [word],
        "confidence": confidence,
    }


def test_enumerate_retains_instances_not_distinct_tokens():
    text = (
        "The 10 other men waited in the quiet hall.\n"
        "A second line carries normal author words here.\n"
        "The 10 other men waited once more.\n"
    )
    pages = [{"page": 7, "text": text}]
    sites = enumerate_sites(pages, ["eng"])

    tens = [s for s in sites if s["word"] == "10"]
    assert len(tens) == 2
    assert tens[0]["site_id"] != tens[1]["site_id"]
    assert tens[0]["line"] != tens[1]["line"]
    assert all(s["page"] == 7 for s in sites)
    assert all(SITE_KEYS <= set(s) for s in sites)
    lines = text.split("\n")
    for site in sites:
        assert lines[site["line"]][site["start"]:site["end"]] == site["word"]


def test_context_is_three_printed_lines_either_side():
    lines = [f"The clean line {i} stays here." for i in range(10)]
    lines[5] = "The 10 other men waited here."
    pages = [{"page": 2, "text": "\n".join(lines)}]

    site = next(s for s in enumerate_sites(pages, ["eng"]) if s["word"] == "10")
    assert len(site["context"]) == 2 * CONTEXT_LINES + 1
    assert site["context"][CONTEXT_LINES] == lines[5]
    assert site["context"] == lines[2:9]


def test_shape_routes_roman_and_digit_mixed_folios():
    sites = [
        _site("XX1", site_id="p3-l0-0-3", context=["XX1"], confidence=90.0),
        _site("1x", site_id="p4-l9-0-2", context=["1x"], confidence=92.0),
        _site("10", site_id="p5-l2-0-2", cls="flagged_word_site", context=["The 10 other men waited here."],
              confidence=80.0),
    ]

    inference, routed = route_sites(sites)

    assert [s["word"] for s in inference] == ["10"]
    assert {s["word"] for s in routed} == {"XX1", "1x"}
    assert all(s["route_reason"] == "roman_digit_marginal_folio" for s in routed)
    assert "route_reason" not in inference[0]
    assert all("route_reason" not in s for s in sites)


def test_confidence_routes_the_conf_24_site():
    sites = [
        _site("1s", site_id="p6-l2-0-2", confidence=24.0, context=["of the 1s of the plight"]),
        _site("IQI4", site_id="p6-l4-0-4", confidence=70.0, context=["in the IQI4 year"]),
    ]

    inference, routed = route_sites(sites)

    assert [s["word"] for s in inference] == ["IQI4"]
    assert [s["word"] for s in routed] == ["1s"]
    assert routed[0]["route_reason"] == "low_confidence"
    assert 24.0 < CONFIDENCE_FLOOR <= 70.0


def test_confidence_comes_from_word_conf():
    pages = [{
        "page": 3,
        "text": "of the 1s of the plight\nThe clean line stays here.",
        "word_conf": [{"word": "1s", "conf": 24.0, "bbox": (0, 0, 10, 10)}],
    }]

    sites = enumerate_sites(pages, ["eng"])
    site = next(s for s in sites if s["word"] == "1s")
    assert site["confidence"] == 24.0
    inference, routed = route_sites(sites)
    assert "1s" not in {s["word"] for s in inference}
    assert routed[0]["route_reason"] == "low_confidence"


def test_ordinal_guard_keeps_folios_out_of_inference():
    text = "CHAPTER 1st\n" + "\n".join(f"The clean line {i} stays here." for i in range(6)) + "\nXII"
    sites = enumerate_sites([{"page": 12, "text": text}], ["eng"])
    ordinals = [s for s in sites if s["word"] in ("1st", "XII")]
    assert len(ordinals) == 2
    assert all(s["class"] == "ordinal_folio" for s in ordinals)

    inference, routed = route_sites(ordinals + [_site("2nd", site_id="p12-l0-0-3", confidence=95.0)])
    assert inference == []
    assert {s["word"] for s in routed} == {"1st", "XII", "2nd"}
    assert all(s["route_reason"] == "ordinal_guard" for s in routed)


def test_one_chat_json_call_for_many_sites():
    pages = [
        {"page": n, "text": "\n".join(f"The 10 other men waited here. {n}" for _ in range(3))}
        for n in (1, 2, 3)
    ]
    sites = enumerate_sites(pages, ["eng"])
    inference, routed = route_sites(sites)
    assert len(inference) >= 6
    assert routed == []
    llm = _LLM({"proposals": [{"site_id": s["site_id"], "after": "no"} for s in inference]})
    settings = OcrQualitySettings()

    proposals, stats = cleanup_sites(llm, inference, pages, settings)

    assert len(llm.calls) == 1
    assert stats["calls"] == 1
    assert stats["prompt_chars"] == len(llm.calls[0]["user"])
    assert stats["failure_reason"] is None
    assert llm.calls[0]["temperature"] == settings.llm_cleanup_temperature
    assert llm.calls[0]["max_tokens"] == 32768
    assert "proposals" in llm.calls[0]["system"]
    assert all(s["site_id"] in llm.calls[0]["user"] for s in inference)
    assert "Tokens mixing digits and letters" not in llm.calls[0]["user"]  # class is flagged_word_site
    assert "dictionary word-site check" in llm.calls[0]["user"]
    assert len(proposals) == len(inference)
    assert all(set(p) == {"site_id", "page", "before", "after", "class"} for p in proposals)
    assert all(p["before"] == "10" and p["after"] == "no" for p in proposals)


@pytest.mark.parametrize("reply", [
    None,
    [],
    {"proposals": "nope"},
    {"proposals": []},
    {"proposals": ["x"]},
    {"proposals": [{"site_id": "p999-l0-0-2", "after": "no"}]},
    {"proposals": [{"site_id": "p5-l0-0-2", "after": ""}]},
    {"proposals": [{"site_id": "p5-l0-0-2", "after": 42}]},
])
def test_malformed_replies_with_no_valid_proposals_fail_closed(reply):
    pages = [{"page": 5, "text": "The 10 other men waited here."}]
    sites = enumerate_sites(pages, ["eng"])
    llm = _LLM(reply)

    proposals, stats = cleanup_sites(llm, sites, pages, OcrQualitySettings())

    assert proposals == []
    assert stats["calls"] == 1
    assert isinstance(stats["failure_reason"], str) and stats["failure_reason"]


def test_one_bad_proposal_does_not_discard_the_valid_ones():
    pages = [{"page": 5, "text": "The 10 other men waited here.\nThe 10 other men waited again."}]
    sites = enumerate_sites(pages, ["eng"])
    assert len(sites) == 2
    valid_id = sites[0]["site_id"]
    llm = _LLM({"proposals": [
        {"site_id": "p999-l0-0-2", "after": "no"},
        {"site_id": valid_id, "after": "no"},
        {"site_id": sites[1]["site_id"], "after": ""},
    ]})

    proposals, stats = cleanup_sites(llm, sites, pages, OcrQualitySettings())

    assert [p["site_id"] for p in proposals] == [valid_id]
    assert proposals[0]["after"] == "no"
    assert stats["failure_reason"] is None
    assert [r["site_id"] for r in stats["rejected_proposals"]] == ["p999-l0-0-2", sites[1]["site_id"]]


def test_duplicate_site_id_keeps_the_first_proposal_and_rejects_the_second():
    pages = [{"page": 5, "text": "The 10 other men waited here."}]
    sites = enumerate_sites(pages, ["eng"])
    sid = sites[0]["site_id"]
    llm = _LLM({"proposals": [
        {"site_id": sid, "after": "no"},
        {"site_id": sid, "after": "so"},
    ]})

    proposals, stats = cleanup_sites(llm, sites, pages, OcrQualitySettings())

    assert [(p["site_id"], p["after"]) for p in proposals] == [(sid, "no")]
    assert stats["failure_reason"] is None
    assert stats["rejected_proposals"] == [{"site_id": sid, "reason": f"duplicate site_id {sid!r}"}]


def test_prompt_prints_shared_context_once_per_sentence():
    pages = [{
        "page": 5,
        "text": "The 10 other 10 men waited here.\nA clean line stays.",
    }]
    sites = [s for s in enumerate_sites(pages, ["eng"]) if s["word"] == "10"]
    assert len(sites) == 2
    llm = _LLM({"proposals": [{"site_id": s["site_id"], "after": "no"} for s in sites]})

    _, stats = cleanup_sites(llm, sites, pages, OcrQualitySettings())

    prompt = llm.calls[0]["user"]
    assert prompt.count("The 10 other 10 men waited here.") == 1
    assert prompt.count("[page 5 context]") == 1
    assert "Damage classes:" in prompt
    assert prompt.count("- flagged_word_site:") == 1
    assert len(prompt) < 1500
    assert stats["prompt_chars"] == len(prompt)


def test_llm_error_preserves_text_with_a_reason():
    pages = [{"page": 5, "text": "The 10 other men waited here."}]
    sites = enumerate_sites(pages, ["eng"])
    llm = _LLM(RuntimeError("endpoint returned no content"))

    proposals, stats = cleanup_sites(llm, sites, pages, OcrQualitySettings())

    assert proposals == []
    assert "llm_error" in stats["failure_reason"]
    assert "original preserved" in stats["failure_reason"]


def test_position_based_apply_does_not_corrupt_another_short_token():
    pages = [{"page": 5, "text": "fight. ry did not wait\nand ry remains printed here"}]
    sites = enumerate_sites(pages, ["eng"])
    site = next(s for s in sites if s["word"] == "ry" and s["line"] == 0)
    assert site["class"] == "clipped_line"
    proposal = {"site_id": site["site_id"], "page": 5, "before": "ry", "after": "Germany", "class": "clipped_line"}

    out = apply_proposals(pages, [proposal])

    assert out[0]["text"] == "fight. Germany did not wait\nand ry remains printed here"
    assert pages[0]["text"] == "fight. ry did not wait\nand ry remains printed here"
    assert out[0] is not pages[0]


def test_apply_skips_and_records_a_span_that_no_longer_holds_the_token():
    pages = [{"page": 5, "text": "fight. ry did not wait"}]
    proposal = {"site_id": "p5-l0-7-9", "page": 5, "before": "zz", "after": "Germany", "class": "clipped_line"}

    out = apply_proposals(pages, [proposal])

    assert out[0]["text"] == pages[0]["text"]
    assert out[0]["site_cleanup_skipped"] == [{"site_id": "p5-l0-7-9", "reason": "span_mismatch"}]


def test_verify_cleanup_integration():
    pages = [{"page": 8, "text": "fight. ry did not wait\nThe 10 other men waited here"}]
    sites = enumerate_sites(pages, ["eng"])
    inference, _ = route_sites(sites)
    after = {"ry": "Germany", "10": "no"}
    by_id = {s["site_id"]: s for s in inference}
    llm = _LLM({"proposals": [{"site_id": sid, "after": after[site["word"]]} for sid, site in by_id.items()]})
    assert len(by_id) == 2

    cleaned, result = run_site_cleanup(llm, pages, OcrQualitySettings(), ["eng"])

    assert len(llm.calls) == 1
    assert cleaned[0]["text"] == "fight. Germany did not wait\nThe no other men waited here"
    assert result["stats"]["calls"] == 1
    assert result["stats"]["prompt_chars"] > 0
    assert result["stats"]["refused_site_ids"] == []
    assert set(result) == {"sites", "inference_sites", "routed_sites", "records", "stats"}
    assert len(result["records"]) == 1
    record = result["records"][0]
    assert record["page"] == 8
    assert len(record["kept"]) == 2
    assert record["reverted"] == []
    assert record["structural_revert"] is False


def test_no_client_or_disabled_cleanup_fails_open_with_a_reason():
    pages = [{"page": 8, "text": "fight. ry did not wait"}]
    llm = _LLM({"proposals": []})

    out, result = run_site_cleanup(None, pages, OcrQualitySettings(), ["eng"])
    assert out is pages
    assert result["records"] == []
    assert result["sites"] == [] and result["routed_sites"] == []
    assert "llm_client_unavailable" in result["stats"]["failure_reason"]
    assert result["stats"]["calls"] == 0

    disabled = OcrQualitySettings(llm_cleanup_enabled=False)
    out, result = run_site_cleanup(llm, pages, disabled, ["eng"])
    assert out is pages
    assert llm.calls == []
    assert result["records"] == []
    assert "llm_cleanup_disabled" in result["stats"]["failure_reason"]
