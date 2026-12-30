"""Pipeline-standard mastering declaration loader (#375).

Every recipe reads the same ``recipe/common/mastering-chain.yaml`` through
this module. No recipe keeps a second mastering declaration; a missing
recipe entry fails loudly instead of silently falling back to hardcoded
DSP values.
"""

from __future__ import annotations

import pathlib
from dataclasses import dataclass
from typing import Any

import yaml

from common.audio import room_tone_af

MASTERING_CHAIN_PATH = pathlib.Path(__file__).with_name("mastering-chain.yaml")


@dataclass(frozen=True)
class MasteringConfig:
    recipe: str
    target_rms_db: float
    tp: float
    lra: float
    linear: bool
    resample_rate: int
    limiter_limit: float
    limiter_level: bool
    max_peak_db: float
    max_noise_floor_db: float
    room_tone_head_ms: int
    room_tone_tail_ms: int

    def loudnorm_params(self) -> dict[str, Any]:
        return {
            "I": self.target_rms_db,
            "TP": self.tp,
            "LRA": self.lra,
            "linear": self.linear,
        }

    def filter(self) -> str:
        """FFmpeg filter string for this recipe's declared mastering chain."""
        af = f"loudnorm=I={self.target_rms_db}:TP={self.tp}:LRA={self.lra}"
        if self.linear:
            af += ":linear=true"
        level = "true" if self.limiter_level else "false"
        af += (
            f",aresample={self.resample_rate},"
            f"alimiter=limit={self.limiter_limit}:level={level}"
        )
        return af

    def room_tone_af(self) -> str:
        return room_tone_af(self.room_tone_head_ms, self.room_tone_tail_ms)


def load_mastering_config(
    recipe_name: str,
    path: str | pathlib.Path = MASTERING_CHAIN_PATH,
) -> MasteringConfig:
    chain_path = pathlib.Path(path)
    data = yaml.safe_load(chain_path.read_text()) or {}
    chain = data.get("chain") or {}
    loudnorm = chain.get("loudnorm") or {}
    limiter = chain.get("limiter") or {}
    loudness = data.get("loudness") or {}
    if recipe_name not in loudness:
        raise ValueError(
            f"{chain_path} declares no loudness entry for recipe {recipe_name!r}"
        )
    recipe_loudness = loudness.get(recipe_name) or {}
    qc = data.get("qc") or {}
    room_tone = data.get("room_tone_ms") or {}
    return MasteringConfig(
        recipe=recipe_name,
        target_rms_db=float(recipe_loudness["target_rms_db"]),
        tp=loudnorm["tp"],
        lra=loudnorm["lra"],
        linear=bool(recipe_loudness["linear"]),
        resample_rate=int(chain["resample_rate"]),
        limiter_limit=float(limiter["limit"]),
        limiter_level=bool(limiter["level"]),
        max_peak_db=float(qc["max_peak_db"]),
        max_noise_floor_db=float(qc["max_noise_floor_db"]),
        room_tone_head_ms=int(room_tone["head"]),
        room_tone_tail_ms=int(room_tone["tail"]),
    )
