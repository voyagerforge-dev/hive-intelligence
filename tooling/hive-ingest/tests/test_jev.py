"""Where the Jev key comes from, and that it never shows. `pass` here is a fake script."""
import stat

import pytest
from hivegen.systemone import SystemOnePermanent

from hiveingest.jev import KEY_ENV, PASS_ENTRY, PASS_ENTRY_ENV, Redacted, read_key
from hiveingest.ladder import LadderStopped

FAKE = "invented-key-for-tests"


def fake_pass(tmp_path, monkeypatch, script):
    program = tmp_path / "bin" / "pass"
    program.parent.mkdir()
    program.write_text("#!/bin/sh\n" + script)
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(program.parent))
    monkeypatch.delenv(KEY_ENV, raising=False)
    monkeypatch.delenv(PASS_ENTRY_ENV, raising=False)


def test_the_environment_variable_wins(monkeypatch, tmp_path):
    fake_pass(tmp_path, monkeypatch, "exit 99\n")
    monkeypatch.setenv(KEY_ENV, f"  {FAKE}\n")
    assert read_key() == FAKE


def test_the_key_is_read_from_the_hive_pass_entry(monkeypatch, tmp_path):
    fake_pass(tmp_path, monkeypatch,
              f'[ "$1 $2" = "show {PASS_ENTRY}" ] || exit 2\necho {FAKE}\necho "url: x"\n')
    assert PASS_ENTRY == "hive/typesafe-jev"
    assert read_key() == FAKE


def test_pass_entry_env_overrides_the_default_pass_path(monkeypatch, tmp_path):
    custom = "example-org/hive/typesafe-jev"
    fake_pass(tmp_path, monkeypatch,
              f'[ "$1 $2" = "show {custom}" ] || exit 2\necho {FAKE}\n')
    monkeypatch.setenv(PASS_ENTRY_ENV, f"  {custom}  ")
    assert read_key() == FAKE


@pytest.mark.parametrize("script", ["echo leaked-words >&2\nexit 1\n", "echo\n"])
def test_no_key_stops_the_run_and_names_both_places(monkeypatch, tmp_path, script):
    fake_pass(tmp_path, monkeypatch, script)
    with pytest.raises(LadderStopped) as stop:
        read_key()
    assert KEY_ENV in str(stop.value) and PASS_ENTRY in str(stop.value)
    assert PASS_ENTRY_ENV in str(stop.value)
    assert "leaked-words" not in str(stop.value)


def test_a_general_typesafe_key_is_not_used(monkeypatch, tmp_path):
    fake_pass(tmp_path, monkeypatch, "exit 1\n")
    monkeypatch.setenv("TYPESAFE_API_KEY", "another-product-key")
    with pytest.raises(LadderStopped):
        read_key()


def test_a_missing_pass_program_is_a_clear_stop(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv(KEY_ENV, raising=False)
    monkeypatch.delenv(PASS_ENTRY_ENV, raising=False)
    with pytest.raises(LadderStopped, match="pass"):
        read_key()


def test_an_error_that_echoes_the_key_is_redacted():
    class Echo:
        def ask(self, state, questions, *, model):
            raise SystemOnePermanent(f"401: key {FAKE} refused")

    with pytest.raises(SystemOnePermanent) as stop:
        Redacted(Echo(), FAKE).ask({}, {}, model="m")
    assert FAKE not in str(stop.value) and "401" in str(stop.value)
    assert stop.value.__cause__ is None and stop.value.__suppress_context__
