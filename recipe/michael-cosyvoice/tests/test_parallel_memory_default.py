"""Memory-aware default worker count for the CosyVoice recipe.

Live TonyB Docker run (16 GB Docker RAM, 12 GB RTX 3080 Ti): the declared
default of 2 parallel workers spawned two processes that each loaded their
own CosyVoice 3 instance, and both died during model load. Without an
explicit RECIPE_PARALLEL the default must drop to what memory can hold.
"""

from __future__ import annotations

import pathlib
import sys

RECIPE_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RECIPE_ROOT / "michael-cosyvoice"))
sys.path.insert(0, str(RECIPE_ROOT))
sys.modules.pop("run", None)

import run

GIB = 1 << 30


def _gib(n: float) -> int:
    return int(n * GIB)


def test_16gb_ram_12gb_vram_defaults_to_one_worker():
    assert run.memory_safe_workers(2, ram_bytes=_gib(15.5), vram_bytes=_gib(12), probe=False) == 1


def test_large_ram_and_vram_keep_declared_workers():
    assert run.memory_safe_workers(2, ram_bytes=_gib(64), vram_bytes=_gib(24), probe=False) == 2


def test_large_ram_small_vram_defaults_to_one_worker():
    assert run.memory_safe_workers(2, ram_bytes=_gib(64), vram_bytes=_gib(12), probe=False) == 1


def test_unknown_ram_defaults_to_one_worker():
    assert run.memory_safe_workers(2, ram_bytes=None, vram_bytes=_gib(24), probe=False) == 1


def test_unknown_vram_uses_ram_only():
    assert run.memory_safe_workers(2, ram_bytes=_gib(64), vram_bytes=None, probe=False) == 2
    assert run.memory_safe_workers(2, ram_bytes=_gib(16), vram_bytes=None, probe=False) == 1


def test_never_exceeds_requested_and_never_below_one():
    assert run.memory_safe_workers(2, ram_bytes=_gib(256), vram_bytes=_gib(80), probe=False) == 2
    assert run.memory_safe_workers(4, ram_bytes=_gib(1), vram_bytes=_gib(1), probe=False) == 1


def test_parallel_workers_default_is_memory_aware(monkeypatch):
    monkeypatch.delenv("RECIPE_PARALLEL", raising=False)
    monkeypatch.setattr(run, "available_ram_bytes", lambda: _gib(15.5))
    monkeypatch.setattr(run, "gpu_vram_total_bytes", lambda: _gib(12))
    assert run.parallel_workers() == 1
    monkeypatch.setattr(run, "available_ram_bytes", lambda: _gib(64))
    monkeypatch.setattr(run, "gpu_vram_total_bytes", lambda: _gib(24))
    assert run.parallel_workers() == 2


def test_explicit_recipe_parallel_overrides_memory_check(monkeypatch):
    monkeypatch.setattr(run, "available_ram_bytes", lambda: _gib(4))
    monkeypatch.setattr(run, "gpu_vram_total_bytes", lambda: _gib(4))
    monkeypatch.setenv("RECIPE_PARALLEL", "2")
    assert run.parallel_workers() == 2
    monkeypatch.setenv("RECIPE_PARALLEL", "1")
    assert run.parallel_workers() == 1


def test_available_ram_respects_cgroup_limit(monkeypatch, tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       32000000 kB\nMemAvailable:   30000000 kB\n")
    files = {
        "/sys/fs/cgroup/memory.max": _gib(16),
        "/sys/fs/cgroup/memory.current": _gib(1),
    }
    real_path = pathlib.Path
    monkeypatch.setattr(run.pathlib, "Path", lambda p: meminfo if str(p) == "/proc/meminfo" else real_path(p))
    monkeypatch.setattr(run, "_read_int_file", lambda p: files.get(p))
    assert run.available_ram_bytes() == _gib(15)


def test_available_ram_unlimited_cgroup_uses_host(monkeypatch, tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemAvailable:   8000000 kB\n")
    real_path = pathlib.Path
    monkeypatch.setattr(run.pathlib, "Path", lambda p: meminfo if str(p) == "/proc/meminfo" else real_path(p))
    monkeypatch.setattr(run, "_read_int_file", lambda p: None)  # "max" / unlimited
    assert run.available_ram_bytes() == 8000000 * 1024
