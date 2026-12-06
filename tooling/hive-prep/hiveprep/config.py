"""Typed settings for the OKF doc-prep pipeline (env / .env backed)."""
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def parse_temperature(raw: object, setting: str) -> object:
    """Resolve a temperature setting: blank is 0, `omit` is None (send no field), else a number."""
    if not isinstance(raw, str):
        return raw
    text = raw.strip()
    if not text:
        return 0.0
    if text.lower() == "omit":
        return None
    try:
        return float(text)
    except ValueError:
        raise ValueError(f"{setting}={raw!r} is not a number or 'omit'") from None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Filesystem: raw corpus in, work intermediates, atomic markdown out.
    corpus_root: str = ""
    work_dir: str = "./hive-work"
    atomic_dir: str = "./hive-work/atomic"

    # Docling, the preferred text-tier converter. Empty base → pymupdf4llm only.
    docling_base: str = ""
    docling_api_key: str = ""
    docling_timeout_s: int = 300
    docling_ca_bundle: str = ""
    prefer_docling: bool = True

    # Qwen3.8-27B, vision tier (OpenAI-compatible /v1/chat/completions with image_url).
    qwen_base: str = ""
    qwen_api_key: str = ""
    qwen_model: str = "qwen3.8-27b"
    qwen_timeout_s: int = 600
    # Sampling temperature for the vision model's calls. Unset or blank sends 0, as the engine
    # always did. `omit` sends no `temperature` field, which a model that rejects it needs
    # (current Claude models answer HTTP 400 "`temperature` is deprecated for this model").
    qwen_temperature: float | None = 0.0

    @field_validator("qwen_temperature", mode="before")
    @classmethod
    def _temperature(cls, v: object) -> object:
        return parse_temperature(v, "QWEN_TEMPERATURE")

    # Routing: avg extractable chars/page >= this → text tier; below + image-dominant → vision.
    vision_min_chars: int = 100
    # LibreOffice parallel workers for normalize.
    lo_jobs: int = 8

    # Boilerplate stripping, scrub copyright/trademark/confidentiality/page-number noise from
    # converted markdown before it is written as an atomic doc. strip_product selects the
    # <product>.yaml ruleset (falls back to default.yaml). Set strip_boilerplate=false to disable.
    strip_boilerplate: bool = True
    # "default" is the generic rule set. Vendor-specific rules live in a
    # <product>.yaml beside it and are opt-in: a rule set tuned for one vendor's
    # boilerplate will happily delete another's prose.
    strip_product: str = "default"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
