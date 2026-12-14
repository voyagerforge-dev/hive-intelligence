"""Which handler takes a file. Every file gets an answer, and a silent skip is not one."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from hiveingest.names import shown
from hiveingest.pins import RoutingError

if TYPE_CHECKING:
    from hiveingest.handlers.base import FileContext, Handler

CATCH_ALL = "catch-all"
_UNREAD = {"swagger": "Swagger 2.0: hive-apispec reads OpenAPI 3 only"}
CLAIMED, AMBIGUOUS, UNHANDLED, EXCLUDED = "claimed", "ambiguous", "unhandled", "excluded"
STATES = (CLAIMED, AMBIGUOUS, UNHANDLED, EXCLUDED)
# The reason of a file the credential check excluded starts with this and ends with the kind.
CREDENTIAL_REASON = "credential: "


def credential_reason(kind: str, member: str | None = None) -> str:
    """The reason of an excluded credential file. `member` names the part of an archive or an
    Office package that holds it."""
    return CREDENTIAL_REASON + kind + (f" (member: {shown(member)})" if member else "")


def credential_kind(entry: Mapping[str, object]) -> str:
    """The kind of credential of a file that the check excluded."""
    kind = str(entry["reason"]).removeprefix(CREDENTIAL_REASON)
    return kind.partition(" (member: ")[0] if entry.get("member") else kind


def is_credential(entry: Mapping[str, object]) -> bool:
    """Whether a ledger entry is a file that the credential check excluded."""
    return entry["state"] == EXCLUDED and str(entry["reason"]).startswith(CREDENTIAL_REASON)


class ClaimConflictError(RuntimeError):
    """Two handlers are each certain of one file. One of them is wrong, so the run stops."""


@dataclass(frozen=True)
class MadeClaim:
    handler: str
    strength: str
    evidence: str


@dataclass(frozen=True)
class Route:
    state: str
    handler: str | None
    candidates: tuple[str, ...] = ()
    reason: str | None = None
    claims: tuple[MadeClaim, ...] = ()


def unhandled(reason: str, claims: tuple[MadeClaim, ...] = ()) -> Route:
    return Route(UNHANDLED, CATCH_ALL, reason=reason, claims=claims)


class Registry:
    def __init__(self, handlers: Sequence[Handler]):
        names = [h.name for h in handlers]
        if len(set(names)) != len(names):
            raise ValueError(f"a handler name is registered twice: {', '.join(names)}")
        if CATCH_ALL in names:
            raise ValueError(f"{CATCH_ALL} is the router's own answer, not a handler name")
        self.handlers = tuple(handlers)
        self.names = tuple(names)
        self._by_name = {h.name: h for h in self.handlers}

    def route(self, file: FileContext, pinned: str | None = None) -> Route:
        """Route one file. A pin settles which handler takes it, never a defect or a failure."""
        claims: list[MadeClaim] = []
        failures: list[str] = []
        for handler in self.handlers:
            try:
                claim = handler.claim(file)
            except Exception as error:  # noqa: BLE001 - a crash must leave the file listed
                failures.append(
                    f"handler {handler.name} failed: {type(error).__name__}: {error}"[:300])
                continue
            if claim.strength != "no":
                claims.append(MadeClaim(handler.name, claim.strength, claim.evidence))
        made = tuple(claims)
        if file.detection.defect is not None:
            return unhandled(file.detection.defect, made)
        if failures:
            return unhandled("; ".join(failures), made)
        if pinned is not None:
            target = self._by_name.get(pinned)
            if target is not None and not target.supports_pin(file.detection.format):
                raise RoutingError(
                    f"{shown(file.relative)}: pinned to handler {pinned!r}, which cannot "
                    f"extract or handle format {file.detection.format!r}"
                )
            return Route(CLAIMED, pinned, claims=made)
        certain = [c.handler for c in made if c.strength == "certain"]
        if len(certain) > 1:
            raise ClaimConflictError(
                f"{shown(file.relative)}: handlers {' and '.join(certain)} are each certain of this "
                f"file. Pin it to one of them in a routing file, or correct a claim."
            )
        if certain:
            return Route(CLAIMED, certain[0], claims=made)
        if made:
            return Route(AMBIGUOUS, None, tuple(c.handler for c in made), claims=made)
        fmt = file.detection.format
        return unhandled(_UNREAD.get(fmt, f"no handler claims format {fmt}"))
