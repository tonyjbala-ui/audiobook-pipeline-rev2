"""Book-package contract package (issue #126, POR hc-0/hc-1).

See package_contract.contract for the implementation and module docstring.
"""

from .contract import (
    ARTIFACT_LOGICAL_NAMES,
    DEFAULT_QUALITY_PROFILE,
    MANIFEST_VERSION,
    QUALITY_PROFILES,
    SUPPORTED_MANIFEST_VERSIONS,
    Violation,
    build_manifest,
    chapter_consistency_errors,
    cross_reference_errors,
    pronunciation_errors,
    validate_package_dir,
    validate_package_files,
)
from .recipe_catalog import (
    MinHardware,
    RecipeCatalog,
    RecipeManifestError,
    RecipeSpec,
    StyleSpec,
    catalog_from_manifest,
    load_recipe_catalog,
    manifest_from_catalog,
    resolve_recipe_dir,
)

__all__ = [
    "ARTIFACT_LOGICAL_NAMES",
    "DEFAULT_QUALITY_PROFILE",
    "MANIFEST_VERSION",
    "MinHardware",
    "QUALITY_PROFILES",
    "RecipeCatalog",
    "RecipeManifestError",
    "RecipeSpec",
    "SUPPORTED_MANIFEST_VERSIONS",
    "StyleSpec",
    "Violation",
    "build_manifest",
    "catalog_from_manifest",
    "chapter_consistency_errors",
    "cross_reference_errors",
    "load_recipe_catalog",
    "manifest_from_catalog",
    "pronunciation_errors",
    "resolve_recipe_dir",
    "validate_package_dir",
    "validate_package_files",
]