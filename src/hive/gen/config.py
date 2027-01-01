"""Typed settings for the OKF card pipeline (env / .env backed)."""
from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, field_validator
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

    # Missing local configuration must not authorize a remote read.
    atomic_source: Literal["local", "r2"] = "local"
    atomic_dir: str = ""

    # The card corpus working tree: where the taxonomies, drafts/ and .pipeline/ for a
    # generation pass live, and the concepts/ hive-serve then serves. Named for WHICH tree
    # it is: hive-prep's CORPUS_ROOT is the raw documents going in, this is the cards coming
    # out, and one exported CORPUS_ROOT would otherwise serve both. No default, deliberately.
    # The corpus is a separate repository (since 2026-08-11) and this used to be derived by
    # walking up from __file__, which after the split landed in the engine repository.
    # Nothing failed: the gate-1 lookup found no approved taxonomy there and re-proposed
    # one from scratch on every run.
    card_corpus_root: str = ""

    # Which functional-area slice to generate. Names an area or sub-area defined by the
    # corpus profile. Empty means the whole corpus in one taxonomy, which is rarely what
    # you want: a taxonomy call spanning everything produces a poor taxonomy.
    slice_area: str = ""

    # Local runs may discover corpus-profile.yaml beside ATOMIC_DIR; R2 runs must
    # not inherit vocabulary from an unrelated local source.
    corpus_profile: str = ""

    # R2 is read only with ATOMIC_SOURCE=r2. None of these has a
    # default, including the prefix: it shipped as a real prefix inside a real private
    # bucket, which disclosed that location to everyone who installed the package and let
    # an operator who never set one read a location that was not theirs. Buckets are shared
    # between datasets, so an empty prefix is not "everything I wanted", it is "everything
    # anyone put there". `run.py` refuses, naming the setting, before boto3 is reached.
    r2_endpoint: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket: str = ""
    r2_prefix: str = ""

    bifrost_base: str
    bifrost_api_key: str
    # Provider ids, not gateway aliases: the estate calls OpenRouter directly since
    # 2026-09-06 and OpenRouter has no alias layer, so a bare `minimax-m3` resolves
    # nowhere. Assignment is on the April Flash release because the estate runs one Flash
    # release across packages, not because this tier was measured: the
    # comparison of the two releases was hive-serve card selection only, on a different
    # prompt asking for a different schema. `assign_model` was never run against 0731.
    taxonomy_model: str = "minimax/minimax-m3"
    assign_model: str = "deepseek/deepseek-v4-flash"
    distill_model: str = "minimax/minimax-m3"
    max_chars: int = 24000
    # minimax/minimax-m3 (reasoning) can take >150s for a large taxonomy/distill response;
    # the client timeout must exceed that or every retry times out → 0 results.
    bifrost_timeout_s: int = 300
    # Sampling temperature for the gateway's chat calls. Unset or blank sends 0, as the engine
    # always did. `omit` sends no `temperature` field, which a model that rejects it needs
    # (current Claude models answer HTTP 400 "`temperature` is deprecated for this model").
    bifrost_temperature: float | None = 0.0

    @field_validator("bifrost_temperature", mode="before")
    @classmethod
    def _temperature(cls, v: object) -> object:
        return parse_temperature(v, "BIFROST_TEMPERATURE")


class FacetPassSettings(BaseSettings):
    """Settings for the ingestion facet pass (`hive cards facet-pass`) ONLY.

    Kept separate from `Settings` so the pass runs without the bifrost LLM configuration the
    rest of the pipeline requires: it is a System One-only, key-gated step, and a corpus
    operator stamping facets need not have the generation models (`BIFROST_*`) configured. It
    classifies each card against the closed facet taxonomy so serving can index the labels for
    recall, and is OFF unless BOTH a key and a taxonomy path are set; the defaults leave it
    off, so the normal generation pipeline is unaffected. The model id is opaque and passed
    through as-is; `jev-1.13.0` is the built-in validated posture, any other id must be
    declared in `systemone_calibrated_models` after calibration or the pass stamps nothing.
    Legacy `JEV_*` environment names remain accepted (validation_alias)."""
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    typesafe_api_key: str = ""
    systemone_model: str = Field(
        default="jev-1.13.0",  # pin the version, not a floating alias
        validation_alias=AliasChoices("SYSTEMONE_MODEL", "JEV_MODEL"))
    systemone_timeout_s: float = Field(
        default=30.0, validation_alias=AliasChoices("SYSTEMONE_TIMEOUT_S", "JEV_TIMEOUT_S"))
    systemone_confidence_floor: float = Field(
        default=0.6,  # Choice confidence to stamp a facet (calibratable)
        validation_alias=AliasChoices("SYSTEMONE_CONFIDENCE_FLOOR", "JEV_CONFIDENCE_FLOOR"))
    # Model ids for which the operator declares the configured thresholds calibrated; the
    # validated default (`jev-1.13.0`) is always postured. Any other id without a declaration
    # leaves the pass OFF rather than stamping facets on unproven calibration.
    systemone_calibrated_models: str = ""
    facet_taxonomy_path: str = ""

    @property
    def enabled(self) -> bool:
        """The pass runs only when both an approved key and a taxonomy path are configured."""
        return bool(self.typesafe_api_key.strip()) and bool(self.facet_taxonomy_path.strip())


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
