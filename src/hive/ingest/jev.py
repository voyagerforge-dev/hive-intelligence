"""The Jev client of the ladder, with Hive's own key.

The key comes from `HIVE_INGEST_TYPESAFE_API_KEY` and nowhere else: an operator supplies it by
running the command under `sops exec-env` on the sealed Hive key file. A general
`TYPESAFE_API_KEY` is not read, because it may belong to another product. The key is held in
memory only: it is never printed, logged or written, and an error that echoes it is redacted.
"""
from __future__ import annotations

import os
from typing import Any

from hive.gen.systemone import HttpSystemOne, SystemOne, SystemOnePermanent, SystemOneTransient
from hive.ingest.ladder import LadderStopped

KEY_ENV = "HIVE_INGEST_TYPESAFE_API_KEY"
SOPS_RUN_FORM = "sops exec-env <voyagerforge-infra>/secrets/voyager-desk/typesafe-hive.enc.env '<command>'"


def read_key() -> str:
    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        raise LadderStopped(
            f"no Jev key: {KEY_ENV} is not set. Run the command as {SOPS_RUN_FORM}, "
            f"which sets {KEY_ENV} for that command only.")
    return key


class Redacted:
    """A System One client whose errors never carry the key."""

    def __init__(self, client: SystemOne, key: str):
        self._client, self._key = client, key

    def ask(self, state: Any, questions: dict[str, dict], *, model: str) -> dict:
        try:
            return self._client.ask(state, questions, model=model)
        except (SystemOnePermanent, SystemOneTransient) as error:
            raise type(error)(str(error).replace(self._key, "[key]")) from None


def connect() -> SystemOne:
    key = read_key()
    return Redacted(HttpSystemOne(key, user_agent="hive-ingest"), key)
