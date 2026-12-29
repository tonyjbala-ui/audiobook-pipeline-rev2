"""Issue #340: the publication gate reads the shipped package, not a proxy.

The EPUB is a small real zip; inventory, verdicts and cleanup records are the
same document shapes the acceptance harness hands to `evaluate`.
"""

from __future__ import annotations

import io
import zipfile

from worker.prep import quality_gate


_MIMETYPE = "application/epub+zip"
_CONTAINER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>
"""
_CONTENT_OPF = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Unfinished Victory</dc:title></metadata>
  <manifest><item id="s1" href="section1.xhtml" media-type="application/xhtml+xml"/></manifest>
  <spine><itemref idref="s1"/></spine>
</package>
"""
_CLEAN_LINES = ["The ship left harbor at dawn.", "The crew worked in silence."]
_DEBRIS_LINES = [
    "HISTORIAN'S TESTAMENT xxvii",
    "Chapter One ...................... 10",
    "In TIM\u00ae oF THE BREAKING oF NATIONS",
    "xxvii",
]
_LIMITS = {"max_minor_typos": 3}


def _epub_bytes(lines):
    body = "\n".join("<p>%s</p>" % line for line in lines)
    xhtml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Section</title></head>'
        "<body>%s</body></html>" % body
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(zipfile.ZipInfo("mimetype"), _MIMETYPE, compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", _CONTAINER_XML)
        zf.writestr("OEBPS/content.opf", _CONTENT_OPF)
        zf.writestr("OEBPS/section1.xhtml", xhtml)
    return buf.getvalue()


def _site(page, word):
    return {
        "page": page, "word": word, "count": 1, "positions": [0],
        "class": "unknown", "confidence": None, "status": "declared",
    }


def _inventory(sites):
    return {"version": "0.1", "languages": ["eng"], "sites": sites}


def _verdict(page, word, verdict="confirmed"):
    return {
        "page": page, "word": word, "readings": [word, word],
        "verdict": verdict, "reason": "test verdict",
    }


def _key(verdict):
    return (int(verdict.get("page", 0)), str(verdict.get("word", "")).lower())


def _kept_words(cleanup_records):
    words = set()
    for record in cleanup_records or []:
        if isinstance(record, dict):
            for entry in record.get("kept") or []:
                if isinstance(entry, dict):
                    words.update(str(entry.get("after") or "").lower().split())
    return words


def _plant_wrong_readings(verdicts, kept_words, count=4):
    """Same injection as tests/acceptance/epub_truth.py --plant-failure."""
    candidates = sorted(
        verdicts,
        key=lambda v: (0 if str(v.get("word", "")).lower() in kept_words else 1, _key(v)),
    )
    planted = {_key(v) for v in candidates[:count]}
    out = []
    for verdict in verdicts:
        if _key(verdict) not in planted:
            out.append(verdict)
            continue
        replacement = dict(verdict)
        wrong = "PLANTED-WRONG-%s" % str(verdict.get("word", ""))
        replacement["readings"] = [wrong, wrong]
        replacement["verdict"] = "contradicted"
        replacement["reason"] = "planted wrong reading"
        out.append(replacement)
    return out


def _clean_package():
    epub = _epub_bytes(_CLEAN_LINES)
    inventory = _inventory([
        _site(4, "1919"), _site(4, "xxii"), _site(5, "the"),
        _site(6, "runciman"), _site(7, "zzzz"),
    ])
    adjudication = {"version": "0.1", "verdicts": [
        _verdict(4, "1919"), _verdict(4, "xxii"), _verdict(5, "the"),
        _verdict(6, "runciman"), _verdict(4, "historian's"),
    ]}
    cleanup = [
        {"page": 4, "kept": [
            {"before": "IQI4", "after": "1919", "class": "digit_letter"},
            {"before": "Histrorian's", "after": "Historian's", "class": "unknown"},
            {"before": "xx1", "after": "xxii", "class": "digit_letter"},
        ]},
        {"page": 5, "kept": [{"before": "Tse", "after": "The", "class": "unknown"}]},
    ]
    return epub, inventory, adjudication, cleanup


def test_scanner_debris_produces_garbage_entries_and_fails_the_gate():
    epub = _epub_bytes(_DEBRIS_LINES)

    result = quality_gate.evaluate(epub, _inventory([]), {"verdicts": []}, [], _LIMITS)

    assert result["passed"] is False
    assert len(result["garbage"]) >= 3
    assert all(g.startswith("OEBPS/section1.xhtml: ") for g in result["garbage"])
    for label in ("running header plus roman folio", "dot-leader run", "TIM(R) scanner mark"):
        assert any(label in g for g in result["garbage"]), label
    assert any("garbage content in XHTML" in e for e in result["errors"])

    allowed = quality_gate.evaluate(
        epub, _inventory([]), {"verdicts": []}, [], dict(_LIMITS, allow_garbage=True)
    )
    assert allowed["passed"] is True
    assert allowed["garbage"] == result["garbage"]


def test_unattributed_changes_counts_kept_repairs_without_a_confirmed_verdict():
    epub, inventory, adjudication, cleanup = _clean_package()
    for verdict in adjudication["verdicts"]:
        if _key(verdict) in ((4, "xxii"), (4, "historian's")):
            verdict["verdict"] = "unknown"
            verdict["readings"] = ["", ""]

    result = quality_gate.evaluate(epub, inventory, adjudication, cleanup, _LIMITS)

    assert result["unattributed_changes"] == 2
    assert result["passed"] is False
    assert len(result["errors"]) == 1
    assert "unattributed_changes=2" in result["errors"][0]
    assert "xx1" in result["errors"][0]
    assert "Histrorian's" in result["errors"][0]


def test_clean_package_passes_with_typos_inside_the_budget():
    epub, inventory, adjudication, cleanup = _clean_package()

    result = quality_gate.evaluate(epub, inventory, adjudication, cleanup, _LIMITS)

    assert result["passed"] is True
    assert result["errors"] == []
    assert result["garbage"] == []
    assert result["unattributed_changes"] == 0
    assert result["typos"] == 1
    assert result["declared_sites"] == 5
    assert result["adjudicated"] == 5
    assert result["verdicts_unknown"] == 0

    over_budget = quality_gate.evaluate(
        epub, inventory, adjudication, cleanup, {"max_minor_typos": 0}
    )
    assert over_budget["passed"] is False
    assert any("typos 1 exceed max_minor_typos=0" in e for e in over_budget["errors"])


def test_planted_wrong_readings_turn_the_gate_red():
    epub, inventory, adjudication, cleanup = _clean_package()
    adjudication["verdicts"] = _plant_wrong_readings(
        adjudication["verdicts"], _kept_words(cleanup)
    )

    result = quality_gate.evaluate(epub, inventory, adjudication, cleanup, _LIMITS)

    assert result["passed"] is False
    assert result["unattributed_changes"] == 4
    assert any("contradicted proposal was not reverted" in e for e in result["errors"])
    assert any("typos 4 exceed max_minor_typos=3" in e for e in result["errors"])


def test_describe_returns_a_usable_one_line_summary():
    epub, inventory, adjudication, cleanup = _clean_package()

    green = quality_gate.describe(
        quality_gate.evaluate(epub, inventory, adjudication, cleanup, _LIMITS)
    )
    assert green.startswith("quality gate PASS")
    for field in (
        "typos=1", "garbage=0", "unattributed_changes=0", "declared_sites=5",
        "adjudicated=5", "verdicts_unknown=0",
    ):
        assert field in green, field
    assert "\n" not in green
    assert green == " ".join(green.split())

    adjudication["verdicts"] = _plant_wrong_readings(
        adjudication["verdicts"], _kept_words(cleanup)
    )
    red = quality_gate.describe(
        quality_gate.evaluate(epub, inventory, adjudication, cleanup, _LIMITS)
    )
    assert red.startswith("quality gate FAIL")
    assert "unattributed_changes=4" in red
    assert " | " in red
    assert "\n" not in red


def test_born_digital_epub_with_no_verdicts_passes_on_typo_count():
    epub = _epub_bytes(_CLEAN_LINES)
    inventory = _inventory([
        _site(1, "1919"), _site(1, "runciman"), _site(1, "colour"), _site(1, "zzzz"),
    ])
    adjudication = {
        "version": "0.1", "verdicts": [], "unreadable": 0, "applicable": False,
    }

    result = quality_gate.evaluate(epub, inventory, adjudication, [], _LIMITS)

    assert result["passed"] is True
    assert result["errors"] == []
    assert result["typos"] == 0
    assert result["declared_sites"] == 4
    assert result["adjudicated"] == 0


def test_raster_source_with_no_verdicts_still_fails_including_digit_sites():
    epub = _epub_bytes(_CLEAN_LINES)
    inventory = _inventory([
        _site(4, "1919"), _site(4, "1000"), _site(5, "runciman"), _site(6, "colour"),
    ])

    for adjudication in (
        {"version": "0.1", "verdicts": [], "unreadable": 0},
        {"version": "0.1", "verdicts": [], "unreadable": 0, "applicable": True},
    ):
        result = quality_gate.evaluate(epub, inventory, adjudication, [], _LIMITS)

        assert result["passed"] is False
        assert result["typos"] == 4
        assert any("typos 4 exceed max_minor_typos=3" in e for e in result["errors"])
        assert "1000" in result["errors"][0]


def test_contradicted_verdicts_still_count_as_typos():
    epub = _epub_bytes(_CLEAN_LINES)
    inventory = _inventory([
        _site(1, "alpha"), _site(2, "beta"), _site(3, "gamma"), _site(4, "delta"),
    ])
    verdicts = [
        _verdict(1, "alpha", "contradicted"),
        _verdict(2, "beta", "contradicted"),
        _verdict(3, "gamma", "contradicted"),
        _verdict(4, "delta", "contradicted"),
    ]

    for applicable in (None, False):
        adjudication = {"version": "0.1", "verdicts": verdicts, "unreadable": 0}
        if applicable is not None:
            adjudication["applicable"] = applicable
        result = quality_gate.evaluate(epub, inventory, adjudication, [], _LIMITS)

        assert result["passed"] is False
        assert result["typos"] == 4
        assert any("typos 4 exceed max_minor_typos=3" in e for e in result["errors"])


def test_unknown_verdicts_keep_current_behavior():
    epub = _epub_bytes(_CLEAN_LINES)
    inventory = _inventory([_site(1, "alpha"), _site(2, "beta")])
    adjudication = {
        "version": "0.1",
        "verdicts": [
            _verdict(1, "alpha", "unknown"),
            _verdict(2, "beta", "confirmed"),
        ],
        "unreadable": 1,
    }

    result = quality_gate.evaluate(epub, inventory, adjudication, [], _LIMITS)

    assert result["passed"] is True
    assert result["typos"] == 0
    assert result["verdicts_unknown"] == 1


def test_born_digital_truth_pass_declares_raster_adjudication_not_applicable():
    from worker.prep import worker

    inventory, adjudication, _pages, _cleanup, _languages = worker.author_intent_truth(
        b"", False, [], [], [], [], "eng", {}
    )

    assert adjudication["applicable"] is False
    assert adjudication["verdicts"] == []
    assert inventory["sites"] == []
