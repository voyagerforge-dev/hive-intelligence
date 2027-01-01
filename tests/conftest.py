import pytest

from hive.core.store import SETTING


@pytest.fixture(autouse=True)
def _no_corpus_store(monkeypatch):
    """A developer's own corpus store must never receive what a test generates."""
    monkeypatch.delenv(SETTING, raising=False)
