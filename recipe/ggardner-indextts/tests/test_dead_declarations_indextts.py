"""Dead-declaration guards (#181, #375).

The recipe's dead per-recipe mastering-chain.yaml and packaging.yaml are
gone; mastering comes from the shared declaration every recipe reads.
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent))

sys.modules.pop("run", None)

import yaml  # noqa: E402
import run  # noqa: E402

RECIPE_ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_no_per_recipe_mastering_or_packaging_config_files():
    assert not (RECIPE_ROOT / "mastering-chain.yaml").exists()
    assert not (RECIPE_ROOT / "packaging.yaml").exists()
    manifest = yaml.safe_load((RECIPE_ROOT / "recipe.yaml").read_text())
    assert "mastering" not in manifest
    assert set(manifest.get("packaging", {})) == {"metadata"}


def test_run_reads_shared_mastering_declaration():
    assert run.MASTERING.recipe == "ggardner-indextts"
    assert run.declared_target_lufs() == -18.0
    assert "I=-18.0" in run.MASTERING.filter()
    assert "linear=true" not in run.MASTERING.filter()
