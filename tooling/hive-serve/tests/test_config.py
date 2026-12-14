import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from hiveserve.config import Settings, get_settings


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.lower() in Settings.model_fields:
            monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_settings_reads_env(monkeypatch):
    monkeypatch.setenv("BIFROST_BASE", "http://bf/v1")
    monkeypatch.setenv("BIFROST_API_KEY", "k")
    s = get_settings()
    assert s.bifrost_base == "http://bf/v1"
    assert s.bifrost_api_key == "k"
    # Provider-qualified since 2026-09-06: the estate calls OpenRouter directly and it
    # has no alias layer, so an unqualified `deepseek-v4-flash` resolves nowhere.
    # The April release, deliberately. Flash 0731 was measured on real selection
    # prompts and, unlike this one, produced no usable card_ids list.
    assert s.select_model == "deepseek/deepseek-v4-flash"
    # V4 Pro replaced deepseek-v4, itself a same-day stand-in for minimax-m3, which its
    # provider refuses on an exhausted token plan - and a model that never answers reads
    # as correct 0 / grounded 0.
    assert s.answer_model == "deepseek/deepseek-v4-pro"
    assert s.judge_model == "deepseek/deepseek-v4-pro"
    assert s.bifrost_timeout_s == 300
    assert s.max_cards == 8
    assert s.resolve_depth == 1


def test_legacy_jev_env_names_still_read_after_the_system_one_rename(monkeypatch, tmp_path):
    """The documented JEV_* environment names keep working: an existing deployment's `.env`
    (JEV_MODEL, JEV_MAX_CANDIDATES, JEV_QUERY_DENYLIST, ...) reads unchanged."""
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.lower() in Settings.model_fields:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("JEV_MODEL", "jev-latest")
    monkeypatch.setenv("JEV_TIMEOUT_S", "9")
    monkeypatch.setenv("JEV_MAX_CANDIDATES", "77")
    monkeypatch.setenv("JEV_CONFIDENCE_FLOOR", "0.81")
    monkeypatch.setenv("JEV_QUERY_DENYLIST", "AcmeCorp")
    s = get_settings()
    assert s.systemone_model == "jev-latest"
    assert s.systemone_timeout_s == 9.0
    assert s.systemone_max_candidates == 77
    assert s.systemone_confidence_floor == 0.81
    assert s.systemone_query_denylist == "AcmeCorp"
    # The new canonical names read too, and win over the legacy alias.
    monkeypatch.setenv("SYSTEMONE_MODEL", "acme-typer-3")
    get_settings.cache_clear()
    assert get_settings().systemone_model == "acme-typer-3"
    get_settings.cache_clear()


def test_settings_have_serving_defaults():
    s = Settings(_env_file=None)
    assert s.okf_data_dir
    assert s.host == "127.0.0.1"
    assert s.port == 8000
    assert s.transport == "stdio"
    assert s.okf_default_owner
    assert s.identity_header


def test_the_corpus_settings_have_no_default_to_resolve():
    """Breaking in 0.7.0, and the point of the change.

    Both used to default to a relative path - `../../concepts`, `../../clients` - resolved
    against the working directory, so an unset setting read whatever tree happened to sit
    two levels up rather than refusing. Empty is what makes `require_dir` refuse for
    CONCEPTS_DIR and what `clients_base` reads as off for CLIENTS_DIR; a non-empty default
    reinstates the trap whatever it points at.
    """
    s = Settings(_env_file=None)
    assert s.concepts_dir == ""
    assert s.clients_dir == ""
    assert s.assets_dir == ""


# --------------------------------------------------------------------------
# .env.example is the file a new operator copies to .env. A setting the tool
# refuses to run without therefore has to be IN it: otherwise the refusal
# names a variable that appears nowhere in what they were given. And no path
# in it may be absolute under one machine's home directory, since it is dead
# on every other machine and a dead corpus path does not fail, it finds
# nothing and carries on.
# --------------------------------------------------------------------------

ENV_EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


def _pairs() -> dict[str, str]:
    out = {}
    for line in ENV_EXAMPLE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _settings_from_env_example(tmp_path):
    """Build Settings the way an operator's first run does: .env.example copied to .env."""
    (tmp_path / ".env").write_text(ENV_EXAMPLE.read_text())
    return Settings()


def test_env_example_only_names_real_settings():
    known = set(Settings.model_fields)
    for key in _pairs():
        assert key.lower() in known, f"{key} is not a setting of this package"


def test_env_example_has_no_absolute_path_under_a_home_directory():
    for key, value in _pairs().items():
        assert not value.startswith(("/home/", "/Users/")), \
            f"{key} points into one machine's home: {value}"


def test_a_copied_env_example_leaves_the_corpus_settings_required_and_unset(tmp_path):
    """`run_eval` aborts on an unset CONCEPTS_DIR or EVAL_DIR, so both must be present and
    empty here. CLIENTS_DIR is optional but must still be visible: silently disabled client
    memory is how an eval reports a wrong aggregate."""
    s = _settings_from_env_example(tmp_path)
    pairs = _pairs()
    for key in ("CONCEPTS_DIR", "CLIENTS_DIR", "RECORDS_DIR", "ASSETS_DIR", "EVAL_DIR"):
        assert key in pairs, f"{key} is required to run the eval but is not in .env.example"
    assert s.concepts_dir == ""
    assert s.clients_dir == ""
    assert s.records_dir == ""
    assert s.assets_dir == ""
    assert s.eval_dir == ""


def test_a_copied_env_example_does_not_contradict_the_code_defaults(tmp_path):
    """A value in this file that disagrees with config.py is a silent downgrade for anyone
    who copies it: MAX_CHARS=80000 produced bundles that overran the client's token cap."""
    s = _settings_from_env_example(tmp_path)
    assert s.max_chars == Settings.model_fields["max_chars"].default
    assert s.max_cards == Settings.model_fields["max_cards"].default
    assert s.resolve_depth == Settings.model_fields["resolve_depth"].default
    assert s.record_notice_max_bytes == Settings.model_fields["record_notice_max_bytes"].default
    assert s.record_auto_inline_max_bytes == (
        Settings.model_fields["record_auto_inline_max_bytes"].default
    )


def test_record_bridge_budget_settings_read_env_and_refuse_negative(monkeypatch):
    s = Settings(_env_file=None)
    assert s.record_notice_max_bytes == 2500
    assert s.record_auto_inline_max_bytes == 16000
    monkeypatch.setenv("RECORD_NOTICE_MAX_BYTES", "0")
    monkeypatch.setenv("RECORD_AUTO_INLINE_MAX_BYTES", "8192")
    s2 = Settings(_env_file=None)
    assert s2.record_notice_max_bytes == 0
    assert s2.record_auto_inline_max_bytes == 8192
    monkeypatch.setenv("RECORD_NOTICE_MAX_BYTES", "-1")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
    monkeypatch.setenv("RECORD_NOTICE_MAX_BYTES", "2500")
    monkeypatch.setenv("RECORD_AUTO_INLINE_MAX_BYTES", "-10")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_env_example_matches_the_shipped_model_defaults(tmp_path):
    """A `.env.example` naming a different model from `config.py` makes the documented
    first step - copy it to `.env` - silently change which models the harness calls."""
    s = _settings_from_env_example(tmp_path)
    for field in ("select_model", "answer_model", "judge_model"):
        assert getattr(s, field) == Settings.model_fields[field].default


def test_system_one_batch_budget_reads_env_with_a_config_only_default(monkeypatch):
    """The request budget that bounds a batched relevance judgment is a setting: config.py
    holds its default and the semantic layer takes it as a required keyword, so there is one
    authority instead of a layer constant kept equal by a parity test."""
    assert Settings().systemone_batch_max_bytes == 64_000
    monkeypatch.setenv("SYSTEMONE_BATCH_MAX_BYTES", "12000")
    assert Settings().systemone_batch_max_bytes == 12000


@pytest.mark.parametrize("budget", ["0", "1023"])
def test_system_one_batch_budget_refuses_a_budget_no_request_could_fit(monkeypatch, budget):
    monkeypatch.setenv("SYSTEMONE_BATCH_MAX_BYTES", budget)
    with pytest.raises(ValueError):
        Settings()


def test_system_one_batch_budget_accepts_one_kilobyte(monkeypatch):
    monkeypatch.setenv("SYSTEMONE_BATCH_MAX_BYTES", "1024")
    assert Settings().systemone_batch_max_bytes == 1024


def test_bifrost_temperature_is_zero_by_default(monkeypatch):
    monkeypatch.delenv("BIFROST_TEMPERATURE", raising=False)
    assert Settings().bifrost_temperature == 0.0


def test_bifrost_temperature_reads_a_number_including_zero(monkeypatch):
    monkeypatch.setenv("BIFROST_TEMPERATURE", "0")
    assert Settings().bifrost_temperature == 0.0
    monkeypatch.setenv("BIFROST_TEMPERATURE", "0.7")
    assert Settings().bifrost_temperature == 0.7


def test_blank_bifrost_temperature_reads_as_zero(monkeypatch):
    """`BIFROST_TEMPERATURE=` is what a copied .env.example holds."""
    monkeypatch.setenv("BIFROST_TEMPERATURE", "")
    assert Settings().bifrost_temperature == 0.0


def test_bifrost_temperature_omit_reads_as_none_in_any_case(monkeypatch):
    for value in ("omit", "OMIT", " Omit "):
        monkeypatch.setenv("BIFROST_TEMPERATURE", value)
        assert Settings().bifrost_temperature is None


def test_bifrost_temperature_that_is_not_a_number_is_refused_naming_the_setting(monkeypatch):
    monkeypatch.setenv("BIFROST_TEMPERATURE", "cold")
    with pytest.raises(ValidationError, match="BIFROST_TEMPERATURE"):
        Settings()
