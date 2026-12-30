"""Dead-declaration guards (#181, #375).

Mastering now has one pipeline-standard declaration shared by every recipe;
per-recipe mastering-chain.yaml and packaging.yaml files are gone, and the
manifest carries no dead mastering/packaging knobs.
"""

import pathlib
import sys

import yaml

RECIPE_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RECIPE_ROOT))
sys.path.insert(0, str(RECIPE_ROOT.parent))

sys.modules.pop("run", None)

import run  # noqa: E402


def test_manifest_declares_no_per_recipe_mastering_block():
    manifest = yaml.safe_load((RECIPE_ROOT / "recipe.yaml").read_text())
    assert "mastering" not in manifest, (
        "mastering lives once in recipe/common/mastering-chain.yaml; "
        "recipe.yaml must not duplicate it"
    )


def test_run_py_reads_target_loudness_only_from_shared_mastering():
    source = (RECIPE_ROOT / "run.py").read_text()
    assert 'MANIFEST.get("mastering")' not in source
    assert "MASTERING.target_rms_db" in source


def test_no_per_recipe_mastering_or_packaging_config_files():
    assert not (RECIPE_ROOT / "mastering-chain.yaml").exists()
    assert not (RECIPE_ROOT / "packaging.yaml").exists()
    manifest = yaml.safe_load((RECIPE_ROOT / "recipe.yaml").read_text())
    assert "packaging" not in manifest


def test_retail_sample_duration_lives_in_code_only():
    # packaging.yaml is deleted; the 60s convention is a code constant.
    assert run.RETAIL_SAMPLE_SECONDS == 60
