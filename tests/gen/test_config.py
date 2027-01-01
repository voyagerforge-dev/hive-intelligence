import pytest
from pydantic import ValidationError

from hive.gen.config import FacetPassSettings, Settings, get_settings


def test_facet_pass_settings_read_legacy_jev_env_names(monkeypatch, tmp_path):
    """The documented JEV_* environment names keep working after the System One rename: an
    existing deployment's `.env` reads unchanged."""
    monkeypatch.chdir(tmp_path)  # no stray .env
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("JEV_MODEL", "jev-latest")
    monkeypatch.setenv("JEV_TIMEOUT_S", "7")
    monkeypatch.setenv("JEV_CONFIDENCE_FLOOR", "0.8")
    monkeypatch.setenv("FACET_TAXONOMY_PATH", "tax.yml")
    s = FacetPassSettings()
    assert s.systemone_model == "jev-latest"
    assert s.systemone_timeout_s == 7.0
    assert s.systemone_confidence_floor == 0.8
    assert s.enabled is True


def test_facet_pass_settings_read_new_systemone_env_names(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SYSTEMONE_MODEL", "acme-typer-3")
    monkeypatch.setenv("SYSTEMONE_CALIBRATED_MODELS", "acme-typer-3")
    s = FacetPassSettings()
    assert s.systemone_model == "acme-typer-3"
    assert s.systemone_calibrated_models == "acme-typer-3"


def test_settings_reads_env(monkeypatch, tmp_path):
    # Isolate from the developer's real .env: run in a dir with no .env so only
    # the env vars set here apply and the class defaults can be asserted.
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()
    for k, v in {
        "R2_ENDPOINT": "https://r2", "R2_ACCESS_KEY_ID": "a", "R2_SECRET_ACCESS_KEY": "s",
        "R2_BUCKET": "b", "BIFROST_BASE": "http://bf/v1", "BIFROST_API_KEY": "k",
    }.items():
        monkeypatch.setenv(k, v)
    s = get_settings()
    assert s.r2_bucket == "b"
    # Provider-qualified since 2026-09-06: OpenRouter is called directly and has no
    # alias layer, so an unqualified `minimax-m3` resolves nowhere.
    assert s.taxonomy_model == "minimax/minimax-m3"
    assert s.assign_model == "deepseek/deepseek-v4-flash"
    assert s.max_chars == 24000
    get_settings.cache_clear()


# --------------------------------------------------------------------------
# .env.example is the file a new operator copies to .env. A setting the tool
# refuses to run without therefore has to be IN it: otherwise the refusal
# names a variable that appears nowhere in what they were given. And no path
# in it may be absolute under one machine's home directory, since it is dead
# on every other machine and a dead corpus path does not fail, it finds
# nothing and carries on.
# --------------------------------------------------------------------------

import os
from pathlib import Path

ENV_EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "gen.env.example"


def _pairs() -> dict[str, str]:
    out = {}
    for line in ENV_EXAMPLE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _settings_from_env_example(tmp_path, monkeypatch):
    """Build Settings the way an operator's first run does: .env.example copied to .env."""
    (tmp_path / ".env").write_text(ENV_EXAMPLE.read_text())
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.lower() in Settings.model_fields:
            monkeypatch.delenv(key, raising=False)
    return Settings()


def test_env_example_only_names_real_settings():
    # The package's settings span two classes: the pipeline `Settings` and the Jev-only
    # `FacetPassSettings` (kept separate so the facet pass runs without the bifrost config).
    # `.env.example` is shared, so a named var is real if it belongs to either.
    known = set(Settings.model_fields) | set(FacetPassSettings.model_fields)
    for key in _pairs():
        assert key.lower() in known, f"{key} is not a setting of this package"


def test_env_example_has_no_absolute_path_under_a_home_directory():
    for key, value in _pairs().items():
        assert not value.startswith(("/home/", "/Users/")), \
            f"{key} points into one machine's home: {value}"


def test_a_copied_env_example_leaves_the_card_corpus_root_required_and_unset(tmp_path,
                                                                            monkeypatch):
    """CARD_CORPUS_ROOT aborts the run when unset, so it must be present and empty here:
    present so the operator sees what to fill in, empty because no guess is right."""
    s = _settings_from_env_example(tmp_path, monkeypatch)
    assert "CARD_CORPUS_ROOT" in _pairs()
    assert s.card_corpus_root == ""


def test_env_example_does_not_name_hive_preps_corpus_root():
    """The two are different trees. Naming CORPUS_ROOT here would invite an operator to
    reuse the raw ingest tree as the card corpus, which is a directory and so passes the
    guard - the exact failure the rename removes."""
    assert "CORPUS_ROOT" not in _pairs()


def test_a_copied_env_example_leaves_the_r2_location_required_and_unset(tmp_path, monkeypatch):
    """R2_PREFIX shipped as `example_prefix/`: a real prefix, inside a real private bucket.
    A default that names a real location is two failures at once - it discloses that
    location to everyone who installs the wheel, and an operator who never set one reads a
    location that is not theirs rather than being told to name it. Buckets are shared
    between datasets, so a prefix is not a nicety here. R2_ENDPOINT is refused for the
    neighbouring reason: an empty endpoint_url is rejected by botocore, but as
    `ValueError: Invalid endpoint:` several frames down, which names no setting."""
    s = _settings_from_env_example(tmp_path, monkeypatch)
    assert {"R2_ENDPOINT", "R2_BUCKET", "R2_PREFIX"} <= set(_pairs())
    assert s.r2_endpoint == ""
    assert s.r2_bucket == ""
    assert s.r2_prefix == ""


def test_env_example_matches_the_shipped_model_defaults(tmp_path, monkeypatch):
    """A `.env.example` naming a different model from `config.py` makes the documented
    first step - copy it to `.env` - silently change which models the pipeline calls.
    OpenRouter has no alias layer, so a bare id copied out of here reaches a live endpoint
    and comes back as an unknown model."""
    s = _settings_from_env_example(tmp_path, monkeypatch)
    for field in ("taxonomy_model", "assign_model", "distill_model"):
        assert getattr(s, field) == Settings.model_fields[field].default


def _gateway_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BIFROST_BASE", "http://bf/v1")
    monkeypatch.setenv("BIFROST_API_KEY", "k")


def test_bifrost_temperature_is_zero_by_default(monkeypatch, tmp_path):
    _gateway_env(monkeypatch, tmp_path)
    monkeypatch.delenv("BIFROST_TEMPERATURE", raising=False)
    assert Settings().bifrost_temperature == 0.0


def test_bifrost_temperature_reads_a_number_including_zero(monkeypatch, tmp_path):
    _gateway_env(monkeypatch, tmp_path)
    monkeypatch.setenv("BIFROST_TEMPERATURE", "0")
    assert Settings().bifrost_temperature == 0.0
    monkeypatch.setenv("BIFROST_TEMPERATURE", "0.7")
    assert Settings().bifrost_temperature == 0.7


def test_blank_bifrost_temperature_reads_as_zero(monkeypatch, tmp_path):
    """`BIFROST_TEMPERATURE=` is what a copied .env.example holds."""
    _gateway_env(monkeypatch, tmp_path)
    monkeypatch.setenv("BIFROST_TEMPERATURE", "")
    assert Settings().bifrost_temperature == 0.0


def test_bifrost_temperature_omit_reads_as_none_in_any_case(monkeypatch, tmp_path):
    _gateway_env(monkeypatch, tmp_path)
    for value in ("omit", "OMIT", " Omit "):
        monkeypatch.setenv("BIFROST_TEMPERATURE", value)
        assert Settings().bifrost_temperature is None


def test_bifrost_temperature_that_is_not_a_number_is_refused_naming_the_setting(monkeypatch, tmp_path):
    _gateway_env(monkeypatch, tmp_path)
    monkeypatch.setenv("BIFROST_TEMPERATURE", "cold")
    with pytest.raises(ValidationError, match="BIFROST_TEMPERATURE"):
        Settings()
