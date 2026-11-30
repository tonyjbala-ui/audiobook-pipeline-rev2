"""Helpers for loading a recipe's run.py under a unique module name."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType


def load_recipe_run(run_py: Path, module_name: str) -> ModuleType:
    """Import run.py as `module_name` so two recipes can be tested in one process."""
    run_py = run_py.resolve()
    existing = sys.modules.get(module_name)
    if existing is not None and getattr(existing, "__file__", None) == str(run_py):
        return existing
    # Recipe images import `common.*` with PYTHONPATH=<recipe root>.
    recipe_root = str(run_py.parent.parent)
    if recipe_root not in sys.path:
        sys.path.insert(0, recipe_root)
    spec = importlib.util.spec_from_file_location(module_name, run_py)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load recipe run module from {run_py}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module
