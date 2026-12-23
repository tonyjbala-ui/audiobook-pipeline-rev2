"""The declared capabilities must match the annotation contract."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from common.annotation import AnnotationContract


def test_capabilities_declare_api_engine():
    cap_path = pathlib.Path(__file__).resolve().parents[1] / "engine" / "capabilities.yaml"
    data = __import__("yaml").safe_load(cap_path.read_text())
    assert data["engine"] == "openai-tts-api"
    assert data["output_rate"] == 24000


def test_contract_has_no_inline_tags_and_no_instruct_channel():
    cap_path = pathlib.Path(__file__).resolve().parents[1] / "engine" / "capabilities.yaml"
    contract = AnnotationContract.from_capabilities(cap_path)
    assert contract.inline_tags == ()
    assert contract.instruct_format == ""
    assert contract.instruct_controls == ()
    # Unconfigured contract: clean text, no cues — correct for this engine.
    assert contract.configured is False
