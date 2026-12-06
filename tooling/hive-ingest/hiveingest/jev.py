"""The Jev client of the ladder, with Hive's own key.

The key comes from `HIVE_INGEST_TYPESAFE_API_KEY`, which an operator sets from pass, or from the
pass entry named by `HIVE_INGEST_PASS_ENTRY` (default `hive/typesafe-jev`), read at the moment it
is first needed. A general `TYPESAFE_API_KEY` is not read, because it may belong to another
product. The key is held in memory only: it is never printed, logged or written, and an error that
echoes it is redacted.
"""
from __future__ import annotations

import os
import subprocess
from typing import Any

from hivegen.systemone import HttpSystemOne, SystemOne, SystemOnePermanent, SystemOneTransient

from hiveingest.ladder import LadderStopped

KEY_ENV = "HIVE_INGEST_TYPESAFE_API_KEY"
PASS_ENTRY_ENV = "HIVE_INGEST_PASS_ENTRY"
PASS_ENTRY = "hive/typesafe-jev"


def pass_entry() -> str:
    return os.environ.get(PASS_ENTRY_ENV, "").strip() or PASS_ENTRY


def _no_key(cause: str, entry: str) -> LadderStopped:
    return LadderStopped(
        f"no Jev key: {cause}. Set {KEY_ENV}, or store the key in the pass entry {entry} "
        f"(set {PASS_ENTRY_ENV} to use another pass path) and unlock pass.")


def read_key() -> str:
    key = os.environ.get(KEY_ENV, "").strip()
    if key:
        return key
    entry = pass_entry()
    try:
        # No standard input: under the MCP server it carries the protocol.
        shown = subprocess.run(["pass", "show", entry], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=60, check=False)
    except FileNotFoundError:
        raise _no_key("the pass program is not installed", entry) from None
    except (OSError, subprocess.TimeoutExpired) as error:
        raise _no_key(f"pass could not run ({type(error).__name__})", entry) from None
    if shown.returncode != 0:
        # Its error output is not repeated: it is not ours to vouch for.
        raise _no_key(f"pass exited with status {shown.returncode}", entry)
    key = shown.stdout.partition("\n")[0].strip()
    if not key:
        raise _no_key("the pass entry is empty", entry)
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
