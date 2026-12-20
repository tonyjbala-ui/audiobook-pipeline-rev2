"""Unit and end-to-end tests for Word .docx input support."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from coordinator.config import Settings, load_settings
from package_contract import cross_reference_errors, validate_package_dir
from worker.prep.docx_parser import DOCX_MEDIA_TYPE, classify_docx_item, parse_docx
from worker.prep.worker import PrepWorker

REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_docx(
    paragraphs: list[tuple[str, str | None]],
    *,
    core: dict[str, str] | None = None,
    raw_body_xml: str | None = None,
) -> bytes:
    """Build a minimal valid .docx archive in memory using stdlib only."""
    if raw_body_xml is not None:
        body_inner = raw_body_xml
    else:
        chunks: list[str] = []
        for text, style in paragraphs:
            ppr = (
                f'<w:pPr><w:pStyle w:val="{escape(style)}"/></w:pPr>'
                if style
                else ""
            )
            chunks.append(
                f'<w:p>{ppr}<w:r><w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>'
            )
        body_inner = "".join(chunks)

    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body_inner}</w:body>"
        "</w:document>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", document_xml)
        if core is not None:
            dc_parts = []
            for tag in ("title", "creator", "subject", "language"):
                if tag in core and core[tag] is not None:
                    dc_parts.append(f"<dc:{tag}>{escape(core[tag])}</dc:{tag}>")
            core_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<cp:coreProperties '
                'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                + "".join(dc_parts)
                + "</cp:coreProperties>"
            )
            zf.writestr("docProps/core.xml", core_xml)
    return buf.getvalue()


def _stub_prep_worker(out: Path) -> PrepWorker:
    """Minimal offline PrepWorker with stub analyzer, Redis, and HTTP clients."""

    class StubAnalyzer:
        def analyze(self, **kwargs):
            return {
                "subject_summary": "A maritime mystery set along a foggy coast.",
                "author_tone": "Atmospheric and measured.",
                "narration_style_recommendations": [
                    {"style": "literary-fiction", "reason": "Rich prose", "confidence": "high"},
                    {"style": "noir-mystery", "reason": "Suspenseful", "confidence": "medium"},
                    {"style": "neutral", "reason": "Clear delivery", "confidence": "low"},
                ],
                "suggested_voice_recipes": [],
            }

        def analyze_chapters(self, **kwargs):
            return []

    class FakeRedis:
        def set(self, name, value, ex=None):
            return True

        def exists(self, name):
            return 0

        def delete(self, name):
            return 1

    class FakeHttp:
        def post(self, url, headers=None, json=None, timeout=None):
            return type(
                "R",
                (),
                {"status_code": 200, "raise_for_status": lambda self=None: None},
            )()

        def get(self, url, headers=None, params=None, timeout=None, stream=None):
            return type(
                "R",
                (),
                {
                    "status_code": 200,
                    "content": b"",
                    "raise_for_status": lambda self=None: None,
                    "json": lambda self=None: {"docs": []},
                },
            )()

    return PrepWorker(
        {
            "node_id": "test-node",
            "coordinator_url": "http://coordinator.local/api/v1",
            "api_key": "test-key",
            "redis_host": "localhost",
            "redis_port": 6379,
            "output_prefix": str(out) + "/",
        },
        http=FakeHttp(),
        redis_client=FakeRedis(),
        analyzer=StubAnalyzer(),
    )


def test_parse_docx_with_heading_styles_and_core_metadata():
    data = _make_docx(
        paragraphs=[
            ("The Glass Harbor", "Title"),
            ("A Coastal Chronicle", None),
            ("Opening Voyage", "Heading1"),
            ("The schooner cleared the breakwater before dawn.", None),
            ("Harbor Lights", "Heading 2"),
            ("Lanterns flickered along the stone quay.", None),
        ],
        core={
            "title": "The Glass Harbor",
            "creator": "Clara Vance",
            "subject": "Maritime Fiction",
            "language": "en",
        },
    )

    doc = parse_docx(data)
    assert doc["format"] == "docx"
    assert doc["cover"] is None
    assert doc["metadata"] == {
        "title": "The Glass Harbor",
        "author": "Clara Vance",
        "subject": "Maritime Fiction",
        "language": "en",
    }
    assert doc["total_pages"] == 3
    assert [p["page"] for p in doc["pages"]] == [1, 2, 3]
    assert [p["item"] for p in doc["pages"]] == ["section-01", "section-02", "section-03"]
    assert all(p["media_type"] == DOCX_MEDIA_TYPE for p in doc["pages"])
    assert all(p["images"] == 0 for p in doc["pages"])
    assert doc["pages"][0]["paragraphs"] == ["The Glass Harbor", "A Coastal Chronicle"]
    assert doc["pages"][1]["paragraphs"] == [
        "Opening Voyage",
        "The schooner cleared the breakwater before dawn.",
    ]
    assert doc["pages"][2]["paragraphs"] == [
        "Harbor Lights",
        "Lanterns flickered along the stone quay.",
    ]


def test_parse_docx_without_core_xml_infers_metadata_and_splits_chapters():
    dialogue_1 = '\u201cHold the lantern higher,\u201d Mira whispered. "Do you see the reef?"'
    dialogue_2 = '"Not yet," Tomas answered, "but the tide is turning fast!"'
    data = _make_docx(
        paragraphs=[
            ("The Silent Sea", None),
            ("by Elena Vance", None),
            ("Chapter 1: Departure", None),
            ("Cold spray swept across the bow as the ferry pulled away from the dock.", None),
            (dialogue_1, None),
            ("Chapter 2: Landfall", None),
            ("A narrow ridge of basalt appeared through the morning mist.", None),
            (dialogue_2, None),
        ],
        core=None,
    )

    doc = parse_docx(data)
    assert doc["format"] == "docx"
    assert doc["metadata"]["title"] == "The Silent Sea"
    assert doc["metadata"]["author"] == "Elena Vance"
    assert doc["metadata"]["subject"] == ""
    assert doc["metadata"]["language"] == ""
    assert doc["total_pages"] == 3
    assert doc["pages"][0]["paragraphs"] == ["The Silent Sea", "by Elena Vance"]
    assert doc["pages"][1]["paragraphs"][0] == "Chapter 1: Departure"
    assert dialogue_1 in doc["pages"][1]["paragraphs"]
    assert doc["pages"][2]["paragraphs"][0] == "Chapter 2: Landfall"
    assert dialogue_2 in doc["pages"][2]["paragraphs"]


def test_parse_docx_handles_tabs_breaks_and_no_headings():
    raw_body = (
        '<w:p><w:r><w:t xml:space="preserve">First   paragraph</w:t><w:tab/>'
        "<w:t>with tab</w:t><w:br/><w:t>and break.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Second paragraph without any headings.</w:t></w:r></w:p>"
    )
    doc = parse_docx(_make_docx([], raw_body_xml=raw_body))
    assert doc["total_pages"] == 1
    assert doc["pages"][0]["item"] == "section-01"
    assert doc["pages"][0]["paragraphs"] == [
        "First paragraph with tab\nand break.",
        "Second paragraph without any headings.",
    ]


def test_classify_docx_item():
    assert classify_docx_item({"text": ""}) == ("skipped", "blank page")
    assert classify_docx_item({"text": "   \n\t  "}) == ("skipped", "blank page")
    assert classify_docx_item({"text": "Body text."}) == ("kept", "body text")


def test_parse_docx_rejects_invalid_archives():
    with pytest.raises(ValueError, match="Invalid DOCX"):
        parse_docx(b"not a zip archive at all")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/styles.xml", "<w:styles/>")
    with pytest.raises(ValueError, match="Invalid DOCX"):
        parse_docx(buf.getvalue())


@pytest.mark.parametrize("bad_format", ["txt", "rtf", "", None, "   "])
def test_prep_worker_rejects_unknown_input_format_without_calling_parse_epub(
    tmp_path, monkeypatch, bad_format
):
    from worker.prep import worker as worker_mod

    epub_called = False

    def _fail_if_called(data):
        nonlocal epub_called
        epub_called = True
        raise AssertionError("parse_epub must not be called for unknown input_format")

    monkeypatch.setattr(worker_mod, "parse_epub", _fail_if_called)

    src = tmp_path / "notes.txt"
    src.write_text("Plain text file.")
    out = tmp_path / "out"
    out.mkdir()
    worker = _stub_prep_worker(out)

    with pytest.raises(ValueError, match="Unsupported input_format"):
        worker.process_job(
            {
                "job_id": "job-bad-fmt",
                "input_format": bad_format,
                "input_url": f"file://{src}",
                "metadata": {"title": "Notes", "author": "Author"},
            }
        )
    assert epub_called is False


def test_prep_worker_end_to_end_docx_valid_package(tmp_path):
    docx_bytes = _make_docx(
        paragraphs=[
            ("The Lighthouse of Harbor Bay", "Title"),
            ("By Clara Vance", None),
            ("Chapter 1: The Arrival", "Heading1"),
            (
                ("The fog rolled in from the harbor before sunrise, drifting past the timber "
                "pilings and muting the sound of the waves against the stone wall. Every lantern "
                "along the narrow pier flickered softly as the mail boat came into view."),
                None,
            ),
            (
                ('"Did you hear the fog bell?" Mira asked as she fastened her wool coat against '
                "the salt wind. She squinted toward the headland where the keeper's cottage stood."),
                None,
            ),
            ("Chapter 2: The Signal", "Heading1"),
            (
                ("Across the dark stretch of water, a single amber beam cut steadily through the "
                "mist and swept the harbor channel from east to west. The crew fell silent on the "
                "foredeck, watching the rhythm of the flashes."),
                None,
            ),
            (
                ('"That is our sign," Tomas replied quietly. "Keep the rudder steady and follow '
                'the buoys until we reach the inner basin."'),
                None,
            ),
        ],
        core={
            "title": "The Lighthouse of Harbor Bay",
            "creator": "Clara Vance",
            "subject": "Fiction",
            "language": "en",
        },
    )
    docx_path = tmp_path / "lighthouse.docx"
    docx_path.write_bytes(docx_bytes)
    out = tmp_path / "out"
    out.mkdir()

    worker = _stub_prep_worker(out)
    package = worker.process_job(
        {
            "job_id": "job-docx-e2e",
            "input_format": "docx",
            "input_url": f"file://{docx_path}",
            "metadata": {},
        }
    )

    assert validate_package_dir(out) == []
    assert package["page_ledger"]["source_format"] == "docx"
    assert package["script"]["source_format"] == "docx"
    assert package["manifest"]["source"]["format"] == "docx"

    ledger_disk = json.loads((out / "page-ledger.json").read_text())
    script_disk = json.loads((out / "script.json").read_text())
    assert ledger_disk["source_format"] == "docx"
    assert ledger_disk["total_items"] == 3
    assert [item["item"] for item in ledger_disk["items"]] == [
        "section-01",
        "section-02",
        "section-03",
    ]

    non_fm_chapters = [ch for ch in script_disk["chapters"] if ch["section"] != "frontmatter"]
    assert [ch["title"] for ch in non_fm_chapters] == ["The Arrival", "The Signal"]
    assert [ch["section"] for ch in non_fm_chapters] == ["chapter-1", "chapter-2"]

    all_text = " ".join(
        seg["text"] for ch in script_disk["chapters"] for seg in ch["segments"]
    )
    assert '"Did you hear the fog bell?"' in all_text
    assert '"That is our sign,"' in all_text


def test_package_contract_cross_reference_accepts_docx():
    ledger = {
        "source_format": "docx",
        "source_file": "book.docx",
        "total_items": 2,
        "items": [
            {"item": "section-01", "action": "kept", "reason": "body text", "section": "chapter-1"},
            {"item": "section-02", "action": "kept", "reason": "body text", "section": "chapter-2"},
        ],
    }
    script = {
        "chapters": [
            {
                "chapter": 1,
                "source_ref": "pages 1-1",
                "segments": [{"id": "seg-1", "source_ref": "section-01", "text": "Hello"}],
            },
            {
                "chapter": 2,
                "source_ref": "pages 2-2",
                "segments": [{"id": "seg-2", "source_ref": "page 2", "text": "World"}],
            },
        ],
        "opening_credits": [],
        "closing_credits": [],
    }
    assert cross_reference_errors(script, ledger) == []

    bad_errors = cross_reference_errors(script, {**ledger, "source_format": "rtf"})
    assert len(bad_errors) == 1
    assert "'pdf', 'epub', or 'docx'" in bad_errors[0]


def test_coordinator_settings_and_job_schema_allow_docx(tmp_path):
    default_settings = Settings(
        coordinator_id="test",
        operator_api_keys=["op-key"],
        postgres_dsn="postgresql://localhost/test",
        redis_host="127.0.0.1",
        redis_port=6379,
        redis_password="",
        redis_db=0,
        s3_endpoint="",
    )
    assert ".docx" in default_settings.upload_allowed_formats
    assert default_settings.upload_allowed_formats == (".pdf", ".epub", ".docx")

    cfg_path = tmp_path / "coordinator.yaml"
    cfg_path.write_text(
        "coordinator_id: test-coord\n"
        "auth:\n"
        "  operator_api_keys: ['op-key']\n"
    )
    loaded = load_settings(cfg_path)
    assert ".docx" in loaded.upload_allowed_formats
    assert loaded.upload_allowed_formats == (".pdf", ".epub", ".docx")

    job_schema = json.loads((REPO_ROOT / "schemas" / "job.json").read_text())
    assert job_schema["properties"]["input_format"]["enum"] == ["pdf", "epub", "docx"]
