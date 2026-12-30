"""The shared mastering declaration must stay inside the ACX loudness window.

The ACX window is -23.0 to -18.0 LUFS inclusive (docs/reference/audio...).
recipe/common/mastering-chain.yaml is the ONE mastering declaration every
recipe reads (#375); every recipe entry must declare loudness inside the
ACX window.
"""

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
ACX_WINDOW = (-23.0, -18.0)
CHAIN_PATH = REPO_ROOT / "recipe" / "common" / "mastering-chain.yaml"


def _chain():
    return yaml.safe_load(CHAIN_PATH.read_text())


def test_shared_mastering_declaration_exists():
    assert CHAIN_PATH.exists()
    assert yaml.safe_load(CHAIN_PATH.read_text()).get("chain")


def test_every_recipe_has_its_own_loudness_entry():
    data = _chain()
    recipe_names = sorted(p.parent.name for p in (REPO_ROOT / "recipe").glob("*/recipe.yaml"))
    entries = sorted((data.get("loudness") or {}).keys())
    assert entries == recipe_names
    per_recipe = [
        p for p in REPO_ROOT.glob("recipe/*/mastering-chain.yaml")
        if p.parent.name != "common"
    ]
    assert per_recipe == []


@pytest.mark.parametrize("name", sorted(
    p.parent.name for p in (REPO_ROOT / "recipe").glob("*/recipe.yaml")
))
def test_declared_loudness_within_acx_window(name):
    data = _chain()
    entry = (data.get("loudness") or {}).get(name) or {}
    i = float(entry["target_rms_db"])
    assert ACX_WINDOW[0] <= i <= ACX_WINDOW[1], (
        f"{name}: declared loudness {i} is outside the ACX window {ACX_WINDOW}"
    )
