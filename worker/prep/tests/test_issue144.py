"""Regression tests for #144: dead pipeline.* imports and structure.run()."""

from __future__ import annotations

import ast
from pathlib import Path

from worker.prep import cleanup, structure, treatise


def test_unknown_words_uses_worker_prep_cleanup(monkeypatch):
    vocab = {"the", "coming", "master"}
    monkeypatch.setattr(cleanup, "known", lambda w: w.lower() in vocab)

    assert structure.unknown_words("The Coming of the Master") == 0
    assert structure.unknown_words("The Cqming of Xyzzy") == 2


def test_treatise_choose_title_uses_fixed_unknown_words(monkeypatch):
    vocab = {"the", "coming", "master"}
    monkeypatch.setattr(cleanup, "known", lambda w: w.lower() in vocab)

    title, used_body = treatise._choose_title("The Coming of the Master", "THE CQMING OF THE MASTER")
    assert title == "The Coming of the Master"
    assert used_body is False


def test_structure_run_removed():
    assert not hasattr(structure, "run")


def test_no_nonexistent_pipeline_imports_in_prep():
    prep_dir = Path(structure.__file__).resolve().parent
    assert not (prep_dir / "chunks.py").exists()

    offenders = []
    for path in prep_dir.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(
                a.name == "pipeline" or a.name.startswith("pipeline.") for a in node.names
            ) or (
                isinstance(node, ast.ImportFrom)
                and node.module
                and (node.module == "pipeline" or node.module.startswith("pipeline."))
            ):
                offenders.append((path.name, node.lineno))
