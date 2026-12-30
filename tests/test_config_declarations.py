"""Dead-config audit guard (#375).

Every config declaration swept by this PR must have a named reader (or a
justified external consumer). This file pins:

* the exact declaration set of every swept file (a planted new key fails),
* a per-key reader/consumer registry — no blanket allowlist,
* behavior of the config loaders: changing a declared key changes the value
  the production loader returns.
"""

from __future__ import annotations

import pathlib
import re

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _flatten(node, prefix=""):
    if isinstance(node, dict):
        if not node:
            yield prefix or "<root>"
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            yield from _flatten(value, path)
    elif isinstance(node, list):
        yield prefix
        if node and all(isinstance(item, dict) for item in node):
            keys = sorted({key for item in node for key in item})
            for key in keys:
                yield f"{prefix}[].{key}"
    else:
        yield prefix


def _declared_keys(rel_path):
    data = yaml.safe_load((REPO_ROOT / rel_path).read_text()) or {}
    return set(_flatten(data))


# key -> reader path (repo-relative) that consumes it
DECLARATIONS = {
    "config/coordinator.yaml": {
        "coordinator_id": "coordinator/config.py",
        "server.host": "coordinator/config.py",
        "server.port": "coordinator/config.py",
        "redis.host": "coordinator/config.py",
        "redis.port": "coordinator/config.py",
        "redis.password": "coordinator/config.py",
        "redis.db": "coordinator/config.py",
        "postgres.host": "coordinator/config.py",
        "postgres.port": "coordinator/config.py",
        "postgres.database": "coordinator/config.py",
        "postgres.user": "coordinator/config.py",
        "postgres.password": "coordinator/config.py",
        "s3.endpoint": "coordinator/config.py",
        "s3.bucket": "coordinator/config.py",
        "s3.access_key": "coordinator/config.py",
        "s3.secret_key": "coordinator/config.py",
        "s3.region": "coordinator/config.py",
        "auth.operator_api_keys": "coordinator/config.py",
        "auth.agent_api_keys": "coordinator/config.py",
        "job.max_retries": "coordinator/main.py",
        "job.visibility_timeout_seconds": "coordinator/main.py",
        "worker.heartbeat_timeout_seconds": "coordinator/config.py",
        "worker.probe_timeout_seconds": "coordinator/config.py",
        "logging.level": "coordinator/config.py",
    },
    "config/supervisor.yaml": {
        "node.id": "supervisor/config.py",
        "coordinator.url": "supervisor/config.py",
        "coordinator.api_key": "supervisor/config.py",
        "coordinator.coordinator_id": "supervisor/config.py",
        "coordinator.ca_file": "supervisor/config.py",
        "redis.host": "supervisor/config.py",
        "redis.port": "supervisor/config.py",
        "redis.password": "supervisor/config.py",
        "redis.db": "supervisor/config.py",
        "docker.images.prep": "supervisor/config.py",
        "docker.images.tts": "supervisor/config.py",
        "docker.images.probe": "supervisor/config.py",
        "working_hours.enabled": "supervisor/config.py",
        "working_hours.start": "supervisor/config.py",
        "working_hours.end": "supervisor/config.py",
        "working_hours.timezone": "supervisor/config.py",
        "idle.timeout_minutes": "supervisor/config.py",
        "heartbeat.interval_seconds": "supervisor/config.py",
        "resilience.startup_retry_seconds": "supervisor/config.py",
        "resilience.retry_initial_seconds": "supervisor/config.py",
        "resilience.retry_max_seconds": "supervisor/config.py",
        "resilience.offline_threshold_seconds": "supervisor/config.py",
        "logging.level": "supervisor/config.py",
        "logging.file": "supervisor/config.py",
    },
    "config/worker-prep.yaml": {
        "worker.node_id": "worker/common/settings.py",
        "worker.type": "worker/common/settings.py",
        "redis.host": "worker/common/settings.py",
        "redis.port": "worker/common/settings.py",
        "redis.password": "worker/common/settings.py",
        "redis.db": "worker/common/settings.py",
        "coordinator.url": "worker/common/settings.py",
        "coordinator.api_key": "worker/common/settings.py",
        "storage.root": "worker/common/settings.py",
        "ocr.dpi": "worker/prep/worker.py",
        "ocr.language": "worker/prep/ocr_cleanup.py",
        "ocr.min_confidence": "worker/prep/ocr_cleanup.py",
        "ocr.min_dict_share": "worker/prep/ocr_cleanup.py",
        "ocr.min_chars": "worker/prep/ocr_cleanup.py",
        "ocr.llm_cleanup.enabled": "worker/prep/ocr_cleanup.py",
        "ocr.llm_cleanup.verify": "worker/prep/ocr_cleanup.py",
        "ocr.llm_cleanup.site_batched": "worker/prep/ocr_cleanup.py",
        "ocr.llm_cleanup.temperature": "worker/prep/ocr_cleanup.py",
        "ocr.llm_cleanup.max_tokens": "worker/prep/ocr_cleanup.py",
        "ocr.llm_cleanup.system_prompt": "worker/prep/ocr_cleanup.py",
        "normalization.indent_pt": "worker/prep/normalization_settings.py",
        "normalization.gap_pt": "worker/prep/normalization_settings.py",
        "normalization.pitch_min_pt": "worker/prep/normalization_settings.py",
        "normalization.pitch_max_pt": "worker/prep/normalization_settings.py",
        "normalization.mid_sentence_min_words": "worker/prep/normalization_settings.py",
        "normalization.running_header_min_pages": "worker/prep/normalization_settings.py",
        "normalization.running_header_max_words": "worker/prep/normalization_settings.py",
        "normalization.header_title_similarity": "worker/prep/normalization_settings.py",
        "normalization.header_band_tolerance_pt": "worker/prep/normalization_settings.py",
        "normalization.header_max_chars": "worker/prep/normalization_settings.py",
        "normalization.header_min_body_chars": "worker/prep/normalization_settings.py",
        "validation.quality_bar.max_minor_typos": "worker/prep/quality_gate.py",
        "validation.quality_bar.allow_garbage": "worker/prep/quality_gate.py",
    },
    "config/worker-tts.yaml": {
        "worker.node_id": "worker/common/settings.py",
        "worker.type": "worker/common/settings.py",
        "redis.host": "worker/common/settings.py",
        "redis.port": "worker/common/settings.py",
        "redis.password": "worker/common/settings.py",
        "redis.db": "worker/common/settings.py",
        "coordinator.url": "worker/common/settings.py",
        "coordinator.api_key": "worker/common/settings.py",
        "storage.root": "worker/common/settings.py",
    },
    "deploy/environments/example.yaml": {
        "alias": "cli/environments.py",
        "machines.coordinator-host.repo": "cli/environments.py",
        "machines.node-host.repo": "cli/environments.py",
        "roles.coordinator.machine": "cli/environments.py",
        "roles.coordinator.state": "cli/environments.py",
        "roles.node.machine": "cli/environments.py",
        "roles.node.state": "cli/environments.py",
        "storage.backend": "cli/environments.py",
    },
    "deploy/examples/coordinator.example.yaml": {
        "role": "cli/state.py",
        "coordinator_id": "cli/_flows/config.py",
        "api_url": "cli/_flows/config.py",
        "redis_bind": "cli/_flows/config.py",
        "redis_advertise": "cli/_flows/config.py",
        "s3_endpoint": "cli/_flows/config.py",
        "s3_bucket": "cli/_flows/config.py",
        "s3_access_key": "cli/_flows/config.py",
        "s3_secret_key": "cli/_flows/config.py",
        "operator_api_key": "cli/_flows/config.py",
        "redis_password": "cli/_flows/config.py",
        "postgres_password": "cli/_flows/config.py",
        "agent_api_key": "cli/_flows/config.py",
    },
    "deploy/examples/node.example.yaml": {
        "role": "cli/state.py",
        "node_id": "cli/_flows/config.py",
        "coordinator_url": "cli/_flows/config.py",
        "coordinator_id": "cli/_flows/config.py",
        "coordinator_ca_file": "cli/_flows/config.py",
        "queues": "cli/_flows/install.py",
        "working_hours.enabled": "cli/_flows/config.py",
        "working_hours.start": "cli/_flows/config.py",
        "working_hours.end": "cli/_flows/config.py",
        "working_hours.timezone": "cli/_flows/config.py",
        "node_api_key": "cli/_flows/config.py",
        "operator_api_key": "cli/_flows/config.py",
        "probe_image": "cli/_flows/config.py",
        "redis.host": "cli/_flows/config.py",
        "redis.port": "cli/_flows/config.py",
        "redis.password": "cli/_flows/config.py",
    },
    "deploy/examples/standalone.example.yaml": {
        "role": "cli/state.py",
        "node_id": "cli/_flows/install.py",
        "coordinator_id": "cli/_flows/config.py",
        "api_url": "cli/_flows/config.py",
        "redis_bind": "cli/_flows/config.py",
        "redis_advertise": "cli/_flows/config.py",
        "s3_endpoint": "cli/_flows/config.py",
        "s3_bucket": "cli/_flows/config.py",
        "s3_access_key": "cli/_flows/config.py",
        "s3_secret_key": "cli/_flows/config.py",
        "operator_api_key": "cli/_flows/config.py",
        "agent_api_key": "cli/_flows/config.py",
        "queues": "cli/_flows/install.py",
        "working_hours.enabled": "cli/_flows/config.py",
        "working_hours.start": "cli/_flows/config.py",
        "working_hours.end": "cli/_flows/config.py",
        "working_hours.timezone": "cli/_flows/config.py",
        "probe_image": "cli/_flows/config.py",
    },
    "recipe/common/mastering-chain.yaml": {
        "chain.loudnorm.tp": "recipe/common/mastering.py",
        "chain.loudnorm.lra": "recipe/common/mastering.py",
        "chain.resample_rate": "recipe/common/mastering.py",
        "chain.limiter.limit": "recipe/common/mastering.py",
        "chain.limiter.level": "recipe/common/mastering.py",
        "loudness.michael-cosyvoice.target_rms_db": "recipe/common/mastering.py",
        "loudness.michael-cosyvoice.linear": "recipe/common/mastering.py",
        "loudness.ggardner-indextts.target_rms_db": "recipe/common/mastering.py",
        "loudness.ggardner-indextts.linear": "recipe/common/mastering.py",
        "loudness.openai-tts.target_rms_db": "recipe/common/mastering.py",
        "loudness.openai-tts.linear": "recipe/common/mastering.py",
        "qc.max_peak_db": "recipe/common/mastering.py",
        "qc.max_noise_floor_db": "recipe/common/mastering.py",
        "room_tone_ms.head": "recipe/common/mastering.py",
        "room_tone_ms.tail": "recipe/common/mastering.py",
    },
}

_COMMON_RECIPE_KEYS = {
    "name": "package_contract/recipe_catalog.py",
    "version": "package_contract/recipe_catalog.py",
    "stack": "package_contract/recipe_catalog.py",
    "min_hardware.gpu": "package_contract/recipe_catalog.py",
    "min_hardware.vram_gb": "package_contract/recipe_catalog.py",
    "min_hardware.ram_gb": "package_contract/recipe_catalog.py",
    "min_hardware.disk_gb": "package_contract/recipe_catalog.py",
    "model.source": "package_contract/recipe_catalog.py",
    "engine.capabilities": "recipe/common/annotation.py",
    "engine.markup_examples": "recipe/common/annotation.py",
    "engine.annotation_prompt": "recipe/common/annotation.py",
    "styles": "package_contract/recipe_catalog.py",
    "styles[].name": "package_contract/recipe_catalog.py",
    "styles[].description": "package_contract/recipe_catalog.py",
    "qc.wpm_band.min_wpm": "recipe/common/qc.py",
    "qc.wpm_band.max_wpm": "recipe/common/qc.py",
    "qc.chunk_leveling.target_rms_db": "recipe/common/chunk_qc.py",
    "qc.chunk_leveling.max_boost_db": "recipe/common/chunk_qc.py",
    "qc.chunk_leveling.max_attenuation_db": "recipe/common/chunk_qc.py",
    "qc.chunk_leveling.peak_ceiling_db": "recipe/common/chunk_qc.py",
    "qc.chunk_leveling.silence_threshold_db": "recipe/common/chunk_qc.py",
    "qc.chunk_leveling.window_ms": "recipe/common/chunk_qc.py",
    "qc.chunk_leveling.dropout_margin_db": "recipe/common/chunk_qc.py",
    "qc.seam_gate.mode": "recipe/common/chunk_qc.py",
    "qc.seam_gate.max_jump_db": "recipe/common/chunk_qc.py",
    "qc.seam_gate.max_silence_gap_ms": "recipe/common/chunk_qc.py",
    "qc.seam_gate.seam_window_ms": "recipe/common/chunk_qc.py",
    "qc.seam_gate.retry_attempts": "recipe/common/chunk_qc.py",
    "image.name": "package_contract/recipe_catalog.py",
    "image.tag": "package_contract/recipe_catalog.py",
}

DECLARATIONS["recipe/michael-cosyvoice/recipe.yaml"] = {
    **_COMMON_RECIPE_KEYS,
    "model.repo": "recipe/michael-cosyvoice/run.py",
    "model.revision": "recipe/michael-cosyvoice/run.py",
    "styles[].prompt": "recipe/michael-cosyvoice/run.py",
    "tts.sample_rate": "recipe/michael-cosyvoice/run.py",
    "tts.synthesis_mode": "recipe/michael-cosyvoice/run.py",
    "tts.speed": "recipe/michael-cosyvoice/run.py",
    "tts.priming": "recipe/michael-cosyvoice/run.py",
    "tts.priming_tail_ms": "recipe/michael-cosyvoice/run.py",
    "tts.priming_whole_max_ms": "recipe/michael-cosyvoice/run.py",
    "tts.overlap_ms": "recipe/michael-cosyvoice/run.py",
    "tts.chunk_size": "recipe/michael-cosyvoice/run.py",
    "tts.voice": "recipe/michael-cosyvoice/run.py",
    "tts.voices.voices/ggardner.wav": "recipe/michael-cosyvoice/run.py",
    "tts.voices.voices/Michael.wav": "recipe/michael-cosyvoice/run.py",
    "tts.seed": "recipe/michael-cosyvoice/run.py",
    "tts.engine_flags.fp16": "recipe/michael-cosyvoice/run.py",
    "tts.engine_flags.trt_flow": "recipe/michael-cosyvoice/run.py",
    "tts.engine_flags.parallel_workers": "recipe/michael-cosyvoice/run.py",
}
DECLARATIONS["recipe/ggardner-indextts/recipe.yaml"] = {
    **_COMMON_RECIPE_KEYS,
    "model.repo": "recipe/ggardner-indextts/run.py",
    "model.revision": "recipe/ggardner-indextts/run.py",
    "styles[].prompt": "recipe/ggardner-indextts/run.py",
    "tts.sample_rate": "recipe/ggardner-indextts/run.py",
    "tts.voice": "recipe/ggardner-indextts/run.py",
    "tts.seed": "recipe/ggardner-indextts/run.py",
    "tts.chunk_size": "recipe/ggardner-indextts/run.py",
    "tts.overlap_ms": "recipe/ggardner-indextts/run.py",
    "tts.duration_factor": "recipe/ggardner-indextts/run.py",
    "tts.emo_alpha": "recipe/ggardner-indextts/run.py",
    "tts.chaining": "recipe/ggardner-indextts/run.py",
    "tts.emotion_mode": "recipe/ggardner-indextts/run.py",
    "tts.emotion_vector": "recipe/ggardner-indextts/run.py",
    "tts.segment_tokens": "recipe/ggardner-indextts/run.py",
    "tts.interval_silence_ms": "recipe/ggardner-indextts/run.py",
    "tts.seam_pause_ms": "recipe/ggardner-indextts/run.py",
    "tts.bitrate": "recipe/ggardner-indextts/run.py",
    "tts.engine_flags.bf16": "recipe/ggardner-indextts/run.py",
    "tts.engine_flags.qwen_emo": "recipe/ggardner-indextts/run.py",
    "tts.engine_flags.parallel_workers": "recipe/ggardner-indextts/run.py",
    "packaging.metadata.narrator": "recipe/ggardner-indextts/run.py",
}
DECLARATIONS["recipe/openai-tts/recipe.yaml"] = {
    **_COMMON_RECIPE_KEYS,
    "model.id": "package_contract/recipe_catalog.py",
    "tts.sample_rate": "recipe/openai-tts/run.py",
    "tts.chunk_size": "recipe/openai-tts/run.py",
    "tts.min_chunk_chars": "recipe/openai-tts/run.py",
    "tts.hard_max_chars": "recipe/openai-tts/run.py",
    "tts.overlap_ms": "recipe/openai-tts/run.py",
    "tts.bitrate": "recipe/openai-tts/run.py",
    "tts.retain_chunk_wavs": "recipe/openai-tts/run.py",
    "tts.retry.max_retries": "recipe/openai-tts/tts_api.py",
    "tts.retry.base_delay_seconds": "recipe/openai-tts/tts_api.py",
    "tts.retry.max_delay_seconds": "recipe/openai-tts/tts_api.py",
    "packaging.metadata.narrator": "recipe/openai-tts/run.py",
}

_CAP_COMMON = {
    "engine": "recipe/common/annotation.py",
    "pronunciation.phoneme.supported": "recipe/common/lexicon.py",
    "pronunciation.alias_respelling.supported": "recipe/common/lexicon.py",
    "pronunciation.alias_respelling.reason": "recipe/common/lexicon.py",
    "annotation_contract.inline_tags": "recipe/common/annotation.py",
    "annotation_contract.punctuation_rules": "recipe/common/annotation.py",
    "annotation_contract.retries": "recipe/common/annotation.py",
}
_INSTRUCT_COMMON = {
    "annotation_contract.instruct_channel.format": "recipe/common/annotation.py",
    "annotation_contract.instruct_channel.controls": "recipe/common/annotation.py",
    "annotation_contract.instruct_channel.max_direction_words": "recipe/common/annotation.py",
}
DECLARATIONS["recipe/michael-cosyvoice/engine/capabilities.yaml"] = {
    **_CAP_COMMON,
    **_INSTRUCT_COMMON,
    "pronunciation.phoneme.renderer": "recipe/common/lexicon.py",
    "pronunciation.phoneme.alphabets": "recipe/common/lexicon.py",
    "annotation_contract.inline_tags[].tag": "recipe/common/annotation.py",
    "annotation_contract.inline_tags[].description": "recipe/common/annotation.py",
    "annotation_contract.inline_tags[].example": "recipe/common/annotation.py",
}
DECLARATIONS["recipe/ggardner-indextts/engine/capabilities.yaml"] = {
    **_CAP_COMMON,
    **_INSTRUCT_COMMON,
    "pronunciation.phoneme.renderer": "recipe/common/lexicon.py",
    "pronunciation.phoneme.template": "recipe/common/lexicon.py",
    "pronunciation.phoneme.alphabets": "recipe/common/lexicon.py",
    "annotation_contract.direction_granularity": "recipe/common/annotation.py",
}
DECLARATIONS["recipe/openai-tts/engine/capabilities.yaml"] = {
    **_CAP_COMMON,
    "pronunciation.phoneme.reason": "recipe/common/lexicon.py",
    "annotation_contract.direction_granularity": "recipe/common/annotation.py",
}

# External-tool declarations: each entry names the external consumer.
EXTERNAL_CONSUMERS = {
    "deploy/dev.env.example": (
        "docker compose (external binary): expands and passes env vars into the "
        "coordinator container; CLI preserves/writes the same values in coordinator.env"
    ),
    "deploy/docker-compose.dev.yml": (
        "docker compose (external binary): parses services/volumes and expands "
        "${VAR} from .env/coordinator.env; audiobookctl copies and rewrites ports"
    ),
}


def test_every_swept_file_is_covered():
    swept = sorted(DECLARATIONS) + sorted(EXTERNAL_CONSUMERS)
    expected = [
        "config/coordinator.yaml",
        "config/supervisor.yaml",
        "config/worker-prep.yaml",
        "config/worker-tts.yaml",
        "deploy/dev.env.example",
        "deploy/docker-compose.dev.yml",
        "deploy/environments/example.yaml",
        "deploy/examples/coordinator.example.yaml",
        "deploy/examples/node.example.yaml",
        "deploy/examples/standalone.example.yaml",
        "recipe/ggardner-indextts/engine/capabilities.yaml",
        "recipe/ggardner-indextts/recipe.yaml",
        "recipe/michael-cosyvoice/engine/capabilities.yaml",
        "recipe/michael-cosyvoice/recipe.yaml",
        "recipe/openai-tts/engine/capabilities.yaml",
        "recipe/openai-tts/recipe.yaml",
        "recipe/common/mastering-chain.yaml",
    ]
    assert sorted(swept) == sorted(expected)
    for rel in swept:
        assert (REPO_ROOT / rel).exists(), rel


def test_declared_keys_match_registry_exactly_and_have_readers():
    for rel, readers in DECLARATIONS.items():
        declared = _declared_keys(rel)
        assert declared == set(readers), (
            f"{rel}: unregistered keys {sorted(declared - set(readers))}; "
            f"stale registry entries {sorted(set(readers) - declared)}"
        )
        for key, reader in readers.items():
            assert reader and not reader.startswith("external:"), f"{rel}:{key} needs a reader"
            assert (REPO_ROOT / reader).exists(), f"{rel}:{key} reader missing: {reader}"


def test_external_allowlist_entries_name_their_consumer():
    for rel, reason in EXTERNAL_CONSUMERS.items():
        assert "docker compose" in reason, f"{rel}: external justification must name the consumer"


def test_dead_files_and_duplicate_recipe_blocks_are_gone():
    assert not list((REPO_ROOT / "recipe").glob("*/packaging.yaml"))
    assert [
        p for p in (REPO_ROOT / "recipe").glob("*/mastering-chain.yaml")
        if p.parent.name != "common"
    ] == []
    for recipe in ("michael-cosyvoice", "ggardner-indextts", "openai-tts"):
        manifest = yaml.safe_load(
            (REPO_ROOT / "recipe" / recipe / "recipe.yaml").read_text()
        )
        assert "mastering" not in manifest
        if recipe == "michael-cosyvoice":
            assert "packaging" not in manifest
        else:
            assert set(manifest["packaging"]) == {"metadata"}


def test_unregistered_key_is_caught(tmp_path):
    """Planted-key proof: a new declaration without a reader fails the guard."""
    synthetic = {"name": "r", "new_dead_knob": {"nested": 1}}
    found = set(_flatten(synthetic))
    allowed = set(DECLARATIONS["recipe/openai-tts/recipe.yaml"])
    assert "new_dead_knob.nested" in found - allowed


def test_compose_env_matches_coordinator_placeholders():
    compose = (REPO_ROOT / "deploy/docker-compose.dev.yml").read_text()
    env_example = {
        line.split("=", 1)[0]
        for line in (REPO_ROOT / "deploy/dev.env.example").read_text().splitlines()
        if line and not line.startswith("#") and "=" in line
    }
    placeholders = set(re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", compose))
    assert placeholders == env_example, (
        f"compose/env mismatch: compose-only={sorted(placeholders - env_example)} "
        f"env-only={sorted(env_example - placeholders)}"
    )
    coordinator = (REPO_ROOT / "config/coordinator.yaml").read_text()
    coordinator_placeholders = set(re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", coordinator))
    assert coordinator_placeholders <= placeholders


def test_coordinator_config_loader_reads_every_declared_key(tmp_path):
    from coordinator.config import load_settings

    data = yaml.safe_load((REPO_ROOT / "config/coordinator.yaml").read_text())
    data.update({
        "coordinator_id": "coord-sentinel",
        "server": {"host": "10.1.2.3", "port": 9123},
        "redis": {"host": "redis-sentinel", "port": 6389, "password": "rw", "db": 4},
        "postgres": {"host": "pg-sentinel", "port": 5439, "database": "db-sentinel", "user": "u-sentinel", "password": "p-sentinel"},
        "s3": {"endpoint": "http://s3-sentinel", "bucket": "bucket-sentinel", "access_key": "ak-sentinel", "secret_key": "sk-sentinel", "region": "eu-sentinel-1"},
        "auth": {"operator_api_keys": ["op-sentinel"], "agent_api_keys": ["agent-sentinel"]},
        "job": {"max_retries": 7, "visibility_timeout_seconds": 1234},
        "worker": {"heartbeat_timeout_seconds": 77, "probe_timeout_seconds": 55},
        "logging": {"level": "DEBUG"},
    })
    path = tmp_path / "coordinator.yaml"
    path.write_text(yaml.safe_dump(data))
    settings = load_settings(path)
    assert settings.coordinator_id == "coord-sentinel"
    assert (settings.host, settings.port) == ("10.1.2.3", 9123)
    assert (settings.redis_host, settings.redis_port, settings.redis_password, settings.redis_db) == ("redis-sentinel", 6389, "rw", 4)
    assert "pg-sentinel:5439/db-sentinel" in settings.postgres_dsn
    assert (settings.s3_endpoint, settings.s3_bucket, settings.s3_access_key, settings.s3_secret_key, settings.s3_region) == (
        "http://s3-sentinel", "bucket-sentinel", "ak-sentinel", "sk-sentinel", "eu-sentinel-1",
    )
    assert settings.operator_api_keys == ["op-sentinel"]
    assert settings.agent_api_keys == ["agent-sentinel"]
    assert settings.raw["job"]["max_retries"] == 7
    assert settings.raw["job"]["visibility_timeout_seconds"] == 1234
    assert settings.heartbeat_timeout_seconds == 77
    assert settings.probe_timeout_seconds == 55
    assert settings.log_level == "DEBUG"


def test_supervisor_config_loader_reads_every_declared_key(tmp_path, monkeypatch):
    from supervisor.config import load_settings

    for var in ("PREP_IMAGE", "TTS_IMAGE", "PROBE_IMAGE"):
        monkeypatch.delenv(var, raising=False)
    data = {
        "node": {"id": "node-sentinel"},
        "coordinator": {"url": "http://coord-sentinel/api/v1/", "api_key": "key-sentinel", "coordinator_id": "cid-sentinel", "ca_file": "/ca/sentinel.pem"},
        "redis": {"host": "redis-sentinel", "port": 6388, "password": "rpass-sentinel", "db": 3},
        "docker": {"images": {"prep": "prep-sentinel", "tts": "tts-sentinel", "probe": "probe-sentinel"}},
        "working_hours": {"enabled": True, "start": "21:30", "end": "06:15", "timezone": "UTC"},
        "idle": {"timeout_minutes": 9},
        "heartbeat": {"interval_seconds": 17},
        "resilience": {"startup_retry_seconds": 111, "retry_initial_seconds": 3, "retry_max_seconds": 44, "offline_threshold_seconds": 222},
        "logging": {"level": "WARNING", "file": "/tmp/sup-sentinel.log"},
    }
    path = tmp_path / "supervisor.yaml"
    path.write_text(yaml.safe_dump(data))
    settings = load_settings(path)
    assert settings.node_id == "node-sentinel"
    assert settings.coordinator_url == "http://coord-sentinel/api/v1"
    assert settings.api_key == "key-sentinel"
    assert settings.coordinator_id == "cid-sentinel"
    assert settings.ca_file == "/ca/sentinel.pem"
    assert (settings.redis_host, settings.redis_port, settings.redis_password, settings.redis_db) == ("redis-sentinel", 6388, "rpass-sentinel", 3)
    assert (settings.prep_image, settings.tts_image, settings.probe_image) == ("prep-sentinel", "tts-sentinel", "probe-sentinel")
    assert settings.working_hours == {"enabled": True, "start": "21:30", "end": "06:15", "timezone": "UTC"}
    assert settings.idle_timeout_seconds == 9 * 60
    assert settings.heartbeat_interval_seconds == 17
    assert settings.startup_retry_seconds == 111
    assert settings.retry_initial_seconds == 3
    assert settings.retry_max_seconds == 44
    assert settings.offline_threshold_seconds == 222
    assert settings.log_level == "WARNING"
    assert settings.log_file == "/tmp/sup-sentinel.log"


def test_shipped_supervisor_config_reads_redis_port_env(monkeypatch):
    from supervisor.config import load_settings

    monkeypatch.setenv("NODE_ID", "n1")
    monkeypatch.setenv("REDIS_PASSWORD", "pw")
    monkeypatch.setenv("REDIS_PORT", "6399")
    monkeypatch.delenv("PREP_IMAGE", raising=False)
    monkeypatch.delenv("TTS_IMAGE", raising=False)
    monkeypatch.delenv("PROBE_IMAGE", raising=False)
    settings = load_settings(REPO_ROOT / "config/supervisor.yaml")
    assert settings.redis_port == 6399


def test_worker_configs_read_every_declared_key():
    from worker.common.settings import flatten_worker_settings
    from worker.prep.normalization_settings import NormalizationSettings
    from worker.prep.ocr_cleanup import OcrQualitySettings, default_ocr_language

    prep = yaml.safe_load((REPO_ROOT / "config/worker-prep.yaml").read_text())
    prep["worker"] = {"node_id": "n-sentinel", "type": "prep"}
    prep["redis"] = {"host": "rh", "port": 6390, "password": "rp", "db": 2}
    prep["coordinator"] = {"url": "http://c/api/v1", "api_key": "ck"}
    prep["storage"] = {"root": "/storage-sentinel"}
    prep["ocr"]["dpi"] = 333
    prep["ocr"]["language"] = "deu"
    prep["ocr"]["min_confidence"] = 71.5
    prep["ocr"]["min_dict_share"] = 0.77
    prep["ocr"]["min_chars"] = 21
    prep["ocr"]["llm_cleanup"] = {
        "enabled": False,
        "verify": False,
        "site_batched": False,
        "temperature": 0.11,
        "max_tokens": 2048,
        "system_prompt": "prompt-sentinel",
    }
    prep["normalization"] = {
        "indent_pt": 1.1, "gap_pt": 2.2, "pitch_min_pt": 3.3, "pitch_max_pt": 4.4,
        "mid_sentence_min_words": 5, "running_header_min_pages": 6,
        "running_header_max_words": 7, "header_title_similarity": 0.55,
        "header_band_tolerance_pt": 8.8, "header_max_chars": 99,
        "header_min_body_chars": 150,
    }
    prep["validation"] = {"quality_bar": {"max_minor_typos": 9, "allow_garbage": True}}

    flat = flatten_worker_settings(prep)
    assert flat["node_id"] == "n-sentinel"
    assert flat["worker_type"] == "prep"
    assert (flat["redis_host"], flat["redis_port"], flat["redis_password"], flat["redis_db"]) == ("rh", 6390, "rp", 2)
    assert flat["coordinator_url"] == "http://c/api/v1"
    assert flat["api_key"] == "ck"
    assert flat["storage_root"] == "/storage-sentinel"
    assert flat["ocr"]["dpi"] == 333
    assert default_ocr_language(flat) == "deu"
    ocr = OcrQualitySettings.from_config(flat)
    assert (ocr.min_confidence, ocr.min_dict_share, ocr.min_chars) == (71.5, 0.77, 21)
    assert (ocr.llm_cleanup_enabled, ocr.llm_cleanup_verify, ocr.site_batched) == (False, False, False)
    assert (ocr.llm_cleanup_temperature, ocr.llm_cleanup_max_tokens, ocr.llm_cleanup_system_prompt) == (0.11, 2048, "prompt-sentinel")
    norm = NormalizationSettings.from_config(flat)
    assert (norm.indent_pt, norm.gap_pt, norm.pitch_min_pt, norm.pitch_max_pt) == (1.1, 2.2, 3.3, 4.4)
    assert (norm.mid_sentence_min_words, norm.running_header_min_pages, norm.running_header_max_words) == (5, 6, 7)
    assert (norm.header_title_similarity, norm.header_band_tolerance_pt, norm.header_max_chars, norm.header_min_body_chars) == (0.55, 8.8, 99, 150)
    assert flat["validation"]["quality_bar"] == {"max_minor_typos": 9, "allow_garbage": True}

    tts = yaml.safe_load((REPO_ROOT / "config/worker-tts.yaml").read_text())
    tts["worker"] = {"node_id": "n-tts", "type": "tts"}
    tts["redis"] = {"host": "rh2", "port": 6391, "password": "rp2", "db": 3}
    tts["coordinator"] = {"url": "http://c2/api/v1", "api_key": "ck2"}
    tts["storage"] = {"root": "/storage-tts"}
    flat_tts = flatten_worker_settings(tts)
    assert flat_tts["node_id"] == "n-tts" and flat_tts["worker_type"] == "tts"
    assert (flat_tts["redis_host"], flat_tts["redis_port"], flat_tts["redis_password"], flat_tts["redis_db"]) == ("rh2", 6391, "rp2", 3)
    assert (flat_tts["coordinator_url"], flat_tts["api_key"], flat_tts["storage_root"]) == ("http://c2/api/v1", "ck2", "/storage-tts")


def test_cli_state_and_env_wiring_for_audited_knobs(tmp_path, monkeypatch):
    from cli._flows.config import render_coordinator_env, render_node_env
    from cli.state import load_state

    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({"role": "not-a-role"}))
    with pytest.raises(SystemExit, match="unknown role"):
        load_state(bad)
    good = tmp_path / "good.yaml"
    good.write_text(yaml.safe_dump({"role": "node"}))
    assert load_state(good)["role"] == "node"

    env = render_coordinator_env(
        {"agent_api_key": "agent-new", "coordinator_id": "cid"},
        {"API_KEY_AGENT": "agent-old", "API_KEY_OPERATOR": "op"},
    )
    assert env["API_KEY_AGENT"] == "agent-new"
    assert render_coordinator_env({"coordinator_id": "cid"}, {"API_KEY_AGENT": "keep-me"})["API_KEY_AGENT"] == "keep-me"
    assert render_coordinator_env({"coordinator_id": "cid"}, {})["API_KEY_AGENT"] == ""

    node_env = render_node_env({"node_id": "n", "coordinator_ca_file": "/etc/ca.pem"})
    assert node_env["COORDINATOR_CA_FILE"] == "/etc/ca.pem"
    assert render_node_env({"node_id": "n"})["COORDINATOR_CA_FILE"] == ""
