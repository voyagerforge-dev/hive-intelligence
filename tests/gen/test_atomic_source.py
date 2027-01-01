"""Source selection contract: missing ATOMIC_DIR must never opt into remote reads."""
import json
import os
import subprocess
import sys

import boto3
import pytest
from botocore.stub import Stubber

from hive.gen.config import get_settings
from hive.gen.run import main

# These call deprecated model stages; tests/test_deprecation.py is what asserts the warning.
pytestmark = pytest.mark.filterwarnings("ignore:hive-gen's model stages:DeprecationWarning")


@pytest.fixture
def source_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("ATOMIC_SOURCE", "ATOMIC_DIR", "CORPUS_PROFILE", "SLICE_AREA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CARD_CORPUS_ROOT", str(tmp_path))
    monkeypatch.setenv("BIFROST_BASE", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("BIFROST_API_KEY", "unused")
    monkeypatch.setenv("R2_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.setenv("R2_BUCKET", "documents")
    monkeypatch.setenv("R2_PREFIX", "atomic/")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "unused")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "unused")
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@pytest.mark.parametrize("atomic", [None, "", "  "])
@pytest.mark.parametrize("source", [None, "local"])
def test_missing_local_source_refuses_before_r2_or_profile(source_env, monkeypatch, atomic, source):
    """The reported fallback must fail at ATOMIC_DIR even with R2 configured."""
    if atomic is not None:
        monkeypatch.setenv("ATOMIC_DIR", atomic)
    if source is not None:
        monkeypatch.setenv("ATOMIC_SOURCE", source)
    monkeypatch.setenv("SLICE_AREA", "receiving")
    result = subprocess.run(
        [sys.executable, "-m", "hive.gen.run"], capture_output=True, text=True, timeout=10,
        check=False,
    )
    assert result.returncode == 1
    assert "ATOMIC_DIR is not set" in result.stderr
    assert "CORPUS_PROFILE" not in result.stderr
    assert not list(source_env.iterdir())


@pytest.mark.parametrize("source", ["", "remote", "R2"])
def test_invalid_source_never_selects_a_reader(source_env, monkeypatch, source):
    """Only the documented local and r2 choices authorize a reader."""
    monkeypatch.setenv("ATOMIC_SOURCE", source)
    monkeypatch.setenv("R2_ENDPOINT", "")
    result = subprocess.run(
        [sys.executable, "-m", "hive.gen.run"], capture_output=True, text=True, timeout=10,
        check=False,
    )
    assert result.returncode != 0
    assert "atomic_source" in result.stderr.lower()
    assert "Input should be 'local' or 'r2'" in result.stderr
    assert not list(source_env.iterdir())


def test_explicit_r2_selects_remote_even_with_a_local_directory(source_env, monkeypatch):
    """Preserving deliberate R2 use must not inherit an unrelated local profile."""
    atomic = source_env / "local" / "atomic"
    atomic.mkdir(parents=True)
    (atomic.parent / "corpus-profile.yaml").write_text("subareas: {broken: {}}\n")
    monkeypatch.setenv("ATOMIC_DIR", str(atomic))
    monkeypatch.setenv("ATOMIC_SOURCE", "r2")
    client = boto3.client(
        "s3", endpoint_url=os.environ["R2_ENDPOINT"],
        aws_access_key_id="unused", aws_secret_access_key="unused",
    )
    with Stubber(client) as stub:
        stub.add_response("list_objects_v2", {"Contents": []},
                          {"Bucket": "documents", "Prefix": "atomic/"})
        monkeypatch.setattr(boto3, "client", lambda *args, **kwargs: client)
        with pytest.raises(SystemExit, match="R2 documents/atomic/ yielded no documents"):
            main()
        stub.assert_no_pending_responses()
    record = json.loads((source_env / "drafts" / ".hive-documents.run.json").read_text())
    assert record["input"] == {"source": "R2 documents/atomic/", "slice": None, "item_count": 0}
    assert record["outcome"] == "failed"
    assert record["failures"] == {"empty_input": 1}


@pytest.mark.parametrize("source", ["local", "r2"])
def test_missing_profile_only_recommends_locations_the_reader_uses(source_env, monkeypatch, source):
    """R2 recovery must not recommend the local profile location it deliberately ignores."""
    atomic = source_env / "atomic"
    atomic.mkdir()
    monkeypatch.setenv("ATOMIC_DIR", str(atomic))
    monkeypatch.setenv("ATOMIC_SOURCE", source)
    monkeypatch.setenv("SLICE_AREA", "receiving")
    result = subprocess.run(
        [sys.executable, "-m", "hive.gen.run"], capture_output=True, text=True, timeout=10,
        check=False,
    )
    assert result.returncode == 1
    assert "no corpus profile found" in result.stderr
    assert "CORPUS_PROFILE" in result.stderr
    assert "working directory" in result.stderr
    assert ("ATOMIC_DIR" in result.stderr) == (source == "local")
    assert not (source_env / "drafts").exists()
