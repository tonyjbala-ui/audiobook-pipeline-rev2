"""Shared mastering-chain declaration drives the mastering step (#375).

Every recipe reads recipe/common/mastering-chain.yaml through
common/mastering.py; no recipe carries a private mastering-chain.yaml.
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent))

sys.modules.pop("run", None)

from common.mastering import MASTERING_CHAIN_PATH, load_mastering_config  # noqa: E402
from run import mastering_filter, mastering_loudnorm_params, mastering_target_lufs  # noqa: E402

# Documented ACX window: -23.0 to -18.0 LUFS inclusive.
ACX_WINDOW = (-23.0, -18.0)


def test_shared_mastering_declaration_exists_and_has_this_recipe_entry():
    cfg = load_mastering_config("michael-cosyvoice")
    assert cfg.recipe == "michael-cosyvoice"
    assert cfg.target_rms_db == -19.5
    assert MASTERING_CHAIN_PATH.exists()


def test_declared_loudness_within_acx_window():
    i = float(mastering_loudnorm_params()["I"])
    assert ACX_WINDOW[0] <= i <= ACX_WINDOW[1], (
        f"declared loudnorm I={i} is outside the ACX window {ACX_WINDOW}"
    )


def test_mastering_filter_carries_declared_loudness():
    params = mastering_loudnorm_params()
    af = mastering_filter()
    assert f"I={params['I']}" in af
    assert "TP=-3" in af
    assert "LRA=11" in af
    assert "linear=true" in af
    assert "aresample=44100" in af
    assert mastering_target_lufs() == params["I"]
