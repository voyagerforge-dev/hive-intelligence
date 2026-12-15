"""Settings, read once from the environment the compose file sets."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .models import CLIP, EMBED, LAYOUT, PADDLEOCR_VL, VERIFY


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _str(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


@dataclass(frozen=True)
class Settings:
    hub_cache: Path
    docling_url: str
    api_key_file: Path
    idle_unload_s: float
    vlm_port: int
    vlm_gpu_memory_utilization: float
    vlm_start_timeout_s: float
    # Free card memory (MiB) a model needs before it is loaded or woken: reference footprint
    # above its idle state on a 12 GiB GPU, rounded up. The wait for it is bounded by
    # gpu_wait_s, after which the request answers 503.
    clip_need_mib: int
    layout_need_mib: int
    vlm_need_mib: int
    vlm_start_need_mib: int
    embed_need_mib: int
    verify_need_mib: int
    embed_model: str
    verify_model: str
    gpu_wait_s: float
    max_upload_bytes: int

    @classmethod
    def from_env(cls) -> Settings:
        cache_raw = (
            os.environ.get("HIVE_READER_HUB_CACHE", "").strip()
            or os.environ.get("HIVE_READER_MODELS_DIR", "").strip()
            or "/models/hub"
        )
        return cls(
            hub_cache=Path(cache_raw),
            docling_url=os.environ.get("HIVE_READER_DOCLING_URL", "http://docling:5001"),
            api_key_file=Path(
                os.environ.get("HIVE_READER_API_KEY_FILE", "/run/hive-reader-secrets/api-key")
            ),
            idle_unload_s=_float("HIVE_READER_IDLE_UNLOAD_SECONDS", 15),
            vlm_port=int(os.environ.get("HIVE_READER_VLM_PORT", 8118)),
            vlm_gpu_memory_utilization=_float("HIVE_READER_VLM_GPU_MEMORY_UTILIZATION", 0.35),
            vlm_start_timeout_s=_float("HIVE_READER_VLM_START_TIMEOUT_SECONDS", 300),
            clip_need_mib=int(os.environ.get("HIVE_READER_CLIP_NEED_MIB", CLIP.vram_mib)),
            layout_need_mib=int(os.environ.get("HIVE_READER_LAYOUT_NEED_MIB", LAYOUT.vram_mib)),
            vlm_need_mib=int(os.environ.get("HIVE_READER_VLM_NEED_MIB", PADDLEOCR_VL.vram_mib)),
            vlm_start_need_mib=int(os.environ.get("HIVE_READER_VLM_START_NEED_MIB", 4600)),
            embed_need_mib=int(os.environ.get("HIVE_READER_EMBED_NEED_MIB", EMBED.vram_mib)),
            verify_need_mib=int(os.environ.get("HIVE_READER_VERIFY_NEED_MIB", VERIFY.vram_mib)),
            embed_model=_str("HIVE_READER_EMBED_MODEL", EMBED.repo),
            verify_model=_str("HIVE_READER_VERIFY_MODEL", VERIFY.repo),
            gpu_wait_s=_float("HIVE_READER_GPU_WAIT_SECONDS", 120),
            max_upload_bytes=int(os.environ.get("HIVE_READER_MAX_PICTURE_BYTES", 40 * 2**20)),
        )

    def api_key(self) -> str | None:
        """The key every request must send as X-Api-Key, or None when the file is absent."""
        try:
            key = self.api_key_file.read_text().strip()
        except FileNotFoundError:
            return None
        return key or None
