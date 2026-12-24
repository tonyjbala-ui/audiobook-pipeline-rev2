"""Unit tests for skipping non-narrated frontmatter chapters during Convert."""

from __future__ import annotations

import functools
import importlib.util
import json
import logging
import pathlib
from types import ModuleType
from typing import Any

import pytest
from common.text import filter_narrated_chapters, is_non_narrated_frontmatter

RECIPE_ROOT = pathlib.Path(__file__).resolve().parents[2]


@functools.cache
def _load_recipe_module(recipe_name: str) -> ModuleType:
    recipe_path = RECIPE_ROOT / recipe_name / "run.py"
    module_name = f"_test_{recipe_name.replace('-', '_')}_run"
    spec = importlib.util.spec_from_file_location(module_name, recipe_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_chapter(
    number: int,
    title: str,
    section: str | None = None,
    *,
    frontmatter: Any = None,
) -> dict[str, Any]:
    chapter: dict[str, Any] = {
        "chapter": number,
        "title": title,
        "segments": [
            {
                "id": f"seg-{number:03d}-001",
                "text": f"Text for {title}.",
                "source_ref": f"page {number + 1}",
                "section": section or f"chapter-{number}",
                "content_type": "author",
            }
        ],
    }
    if section is not None:
        chapter["section"] = section
    if frontmatter is not None:
        chapter["frontmatter"] = frontmatter
    return chapter


class TestIsNonNarratedFrontmatter:
    @pytest.mark.parametrize(
        "chapter",
        [
            {"chapter": 0, "title": "Frontmatter", "section": "frontmatter"},
            {"chapter": 0, "title": "Frontmatter", "section": "  FRONTMATTER  "},
            {"chapter": 0, "title": "Contents", "section": "frontmatter-toc"},
            {"chapter": 0, "title": "Copyright", "section": "Frontmatter-Copyright"},
            {"chapter": 0, "title": "Title Page", "frontmatter": True},
            {
                "chapter": 0,
                "title": "Copyright",
                "section": "chapter-0",
                "frontmatter": True,
            },
        ],
    )
    def test_identifies_frontmatter(self, chapter: dict[str, Any]) -> None:
        assert is_non_narrated_frontmatter(chapter) is True

    @pytest.mark.parametrize(
        "chapter",
        [
            {"chapter": 1, "title": "Chapter One", "section": "chapter-1"},
            {"chapter": 0, "title": "Prologue", "section": "prologue"},
            {"chapter": 1, "title": "Introduction", "section": "introduction"},
            {"chapter": 10, "title": "Epilogue", "section": "epilogue"},
            {"chapter": 1, "title": "Body", "section": "frontmatters"},
            {"chapter": 1, "title": "Body", "section": None},
            {"chapter": 1, "title": "Body"},
            {"chapter": 1, "title": "Body", "section": "chapter-1", "frontmatter": False},
            {"chapter": 1, "title": "Body", "section": "chapter-1", "frontmatter": 1},
            {"chapter": 1, "title": "Body", "section": "chapter-1", "frontmatter": "true"},
            {"chapter": 0, "title": "Dedication", "section": "frontmatter-dedication"},
            {"chapter": 0, "title": "Epigraph", "section": "frontmatter-epigraph"},
        ],
    )
    def test_preserves_narrated_chapters(self, chapter: dict[str, Any]) -> None:
        assert is_non_narrated_frontmatter(chapter) is False


class TestFilterNarratedChapters:
    def test_partitions_frontmatter_and_narrated_in_order(self) -> None:
        fm = _make_chapter(0, "Frontmatter", "frontmatter")
        fm_toc = _make_chapter(0, "Contents", "frontmatter-toc")
        fm_flag = _make_chapter(0, "Copyright", "misc", frontmatter=True)
        prologue = _make_chapter(1, "Prologue", "prologue")
        ch1 = _make_chapter(2, "Chapter One", "chapter-1")
        ch2 = _make_chapter(3, "Chapter Two", "chapter-2")

        narrated, skipped = filter_narrated_chapters(
            [fm, fm_toc, prologue, fm_flag, ch1, ch2]
        )

        assert narrated == [prologue, ch1, ch2]
        assert skipped == [fm, fm_toc, fm_flag]

    def test_handles_all_narrated_all_frontmatter_and_empty(self) -> None:
        ch1 = _make_chapter(1, "Chapter One", "chapter-1")
        fm = _make_chapter(0, "Frontmatter", "frontmatter")

        assert filter_narrated_chapters([ch1]) == ([ch1], [])
        assert filter_narrated_chapters([fm]) == ([], [fm])
        assert filter_narrated_chapters([]) == ([], [])


@pytest.mark.parametrize("recipe_name", ["michael-cosyvoice", "ggardner-indextts"])
class TestRecipeLoadScript:
    def test_skips_chapter_zero_frontmatter_and_preserves_body_chapters(
        self,
        recipe_name: str,
        tmp_path: pathlib.Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        mod = _load_recipe_module(recipe_name)
        script_data = {
            "title": "Sample Book",
            "author": "Sample Author",
            "language": "en",
            "chapters": [
                _make_chapter(0, "Frontmatter", "frontmatter"),
                _make_chapter(1, "Chapter One", "chapter-1"),
                _make_chapter(2, "Chapter Two", "chapter-2"),
            ],
        }
        (tmp_path / "script.json").write_text(json.dumps(script_data))

        with caplog.at_level(logging.INFO, logger="recipe"):
            loaded = mod.load_script(tmp_path)

        assert [ch["chapter"] for ch in loaded["chapters"]] == [1, 2]
        assert [ch["section"] for ch in loaded["chapters"]] == ["chapter-1", "chapter-2"]
        assert any("frontmatter" in record.message.lower() for record in caplog.records)

    def test_preserves_prologue_while_skipping_frontmatter(
        self,
        recipe_name: str,
        tmp_path: pathlib.Path,
    ) -> None:
        mod = _load_recipe_module(recipe_name)
        script_data = {
            "title": "Sample Book",
            "author": "Sample Author",
            "chapters": [
                _make_chapter(0, "Frontmatter", "frontmatter-toc"),
                _make_chapter(1, "Prologue", "prologue"),
                _make_chapter(2, "Chapter One", "chapter-1"),
            ],
        }
        (tmp_path / "script.json").write_text(json.dumps(script_data))

        loaded = mod.load_script(tmp_path)

        assert [ch["section"] for ch in loaded["chapters"]] == ["prologue", "chapter-1"]

    def test_raises_value_error_when_only_frontmatter_exists(
        self,
        recipe_name: str,
        tmp_path: pathlib.Path,
    ) -> None:
        mod = _load_recipe_module(recipe_name)
        script_data = {
            "title": "Frontmatter Only",
            "author": "Sample Author",
            "chapters": [
                _make_chapter(0, "Frontmatter", "frontmatter"),
                _make_chapter(0, "Contents", "frontmatter-toc"),
            ],
        }
        (tmp_path / "script.json").write_text(json.dumps(script_data))

        with pytest.raises(ValueError, match="script.json has no narratable chapters"):
            mod.load_script(tmp_path)

    def test_raises_value_error_when_chapters_empty(
        self,
        recipe_name: str,
        tmp_path: pathlib.Path,
    ) -> None:
        mod = _load_recipe_module(recipe_name)
        (tmp_path / "script.json").write_text(json.dumps({"title": "Empty", "chapters": []}))

        with pytest.raises(ValueError, match="script.json has no chapters"):
            mod.load_script(tmp_path)
