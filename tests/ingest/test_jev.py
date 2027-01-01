"""Where the Jev key comes from, and that it never shows. `pass` here is a fake that must not run."""
import stat

import pytest

from hive.gen.systemone import SystemOnePermanent
from hive.ingest.jev import KEY_ENV, Redacted, read_key
from hive.ingest.ladder import LadderStopped

FAKE = "invented-key-for-tests"
SOPS_FORM = "sops exec-env <sealed-key-file> '<command>'"


def trap_pass(tmp_path, monkeypatch):
    """Put a `pass` on PATH that would answer with a key and leaves a marker if it is run."""
    marker = tmp_path / "pass-was-run"
    program = tmp_path / "bin" / "pass"
    program.parent.mkdir()
    program.write_text(f"#!/bin/sh\ntouch {marker}\necho pass-key\n")
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(program.parent))
    monkeypatch.delenv(KEY_ENV, raising=False)
    return marker


def test_the_environment_variable_is_the_key(monkeypatch, tmp_path):
    marker = trap_pass(tmp_path, monkeypatch)
    monkeypatch.setenv(KEY_ENV, f"  {FAKE}\n")
    assert read_key() == FAKE
    assert not marker.exists()


# Intent, from the rule that this public repository holds no private paths: the message shows how
# to supply the key with a placeholder, never where one operator keeps theirs.
@pytest.mark.parametrize("value", [None, "", "   \n"])
def test_no_key_stops_the_run_and_names_the_sops_run_form(monkeypatch, tmp_path, value):
    marker = trap_pass(tmp_path, monkeypatch)
    if value is not None:
        monkeypatch.setenv(KEY_ENV, value)
    with pytest.raises(LadderStopped) as stop:
        read_key()
    assert KEY_ENV in str(stop.value) and SOPS_FORM in str(stop.value)
    assert "/" not in str(stop.value)
    assert "pass" not in str(stop.value)
    assert not marker.exists()


def test_the_removed_pass_entry_setting_has_no_effect(monkeypatch, tmp_path):
    marker = trap_pass(tmp_path, monkeypatch)
    monkeypatch.setenv("HIVE_INGEST_PASS_ENTRY", "invented/entry")
    with pytest.raises(LadderStopped):
        read_key()
    assert not marker.exists()


def test_a_general_typesafe_key_is_not_used(monkeypatch, tmp_path):
    trap_pass(tmp_path, monkeypatch)
    monkeypatch.setenv("TYPESAFE_API_KEY", "another-product-key")
    with pytest.raises(LadderStopped):
        read_key()


def test_an_error_that_echoes_the_key_is_redacted():
    class Echo:
        def ask(self, state, questions, *, model):
            raise SystemOnePermanent(f"401: key {FAKE} refused")

    with pytest.raises(SystemOnePermanent) as stop:
        Redacted(Echo(), FAKE).ask({}, {}, model="m")
    assert FAKE not in str(stop.value) and "401" in str(stop.value)
    assert stop.value.__cause__ is None and stop.value.__suppress_context__
