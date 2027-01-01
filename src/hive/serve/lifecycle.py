"""Whether a card is current on a day, and which current card replaced one that is not.

Every retrieval tool asks here, so that search, the listing, a bundle and a direct read agree on
which cards are replaced or retired. Only search also leaves out drafts and notes outside their dates.
"""
from __future__ import annotations

from datetime import UTC, date, datetime

from hive.core.corpus import CLIENTS


def today() -> date:
    return datetime.now(UTC).date()


def parse_day(value: object) -> date:
    """Accept YYYY-MM-DD, including YAML's unquoted date representation."""
    if type(value) is date:
        return value
    if isinstance(value, str):
        try:
            day = date.fromisoformat(value)
            if day.isoformat() == value:
                return day
        except ValueError:
            pass
    raise ValueError("expected a calendar date in YYYY-MM-DD form")


def optional_day(value: object) -> date | None:
    return None if value in (None, "") else parse_day(value)


NOT_CURRENT_STATUSES = frozenset({"draft", "pending"})
ENDED_STATUSES = frozenset({"superseded", "retired"})


def _replaced_or_retired(card: dict) -> bool:
    status = card.get("status")
    return isinstance(status, str) and status in ENDED_STATUSES


def is_dated(card: dict) -> bool:
    """Whether status and dates decide if search returns this card.

    They do for every project note, and for a shared concept once it is replaced or retired. No
    check reads the dates of a live shared concept, so a mistyped one must not hide the card.
    """
    return card.get("type") != "concept" or _replaced_or_retired(card)


def exclusion(card: dict, day: date) -> str | None:
    """Why search leaves this card out on `day`, or None."""
    status = card.get("status")
    if card.get("type") == "correction":
        # As `corrections_by_target`: approval alone makes a correction apply, whatever its dates.
        return None if status == "approved" else "not_approved"
    if not is_dated(card):
        return None
    if status is not None and not isinstance(status, str):
        return "invalid_status"
    if status in NOT_CURRENT_STATUSES:
        return "not_approved"
    try:
        since = optional_day(card.get("since"))
        until = optional_day(card.get("until"))
    except ValueError:
        return "invalid_date"  # never treat an unreadable bound as an open interval
    if since is not None and since > day:
        return "not_yet_effective"
    if status in ENDED_STATUSES and until is None:
        return "missing_end_date"
    if until is not None and day >= until:
        return "ended"
    return None


def has_ended(card: dict, day: date) -> bool:
    """Whether the card is replaced or retired on `day`. One whose replacement starts later is
    still current until then."""
    return _replaced_or_retired(card) and exclusion(card, day) is not None


def superseded_ids(card: dict) -> list[str]:
    value = card.get("supersedes")
    if isinstance(value, str):
        return [value]
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def replacements(index: list[dict], card_id: str, day: date) -> list[str]:
    """The cards current on `day` that replaced `card_id`, through any that were replaced in turn.

    A project's card is named only to a reader of that project's own card: the reader of a shared
    card may not know the project exists.
    """
    client = next((row.get("client") for row in reversed(index) if row["id"] == card_id), None)
    newer: dict[str, list[dict]] = {}
    for row in index:
        if row.get("client") in (None, client):
            for old in superseded_ids(row):
                newer.setdefault(old, []).append(row)
    current: list[str] = []
    seen = {card_id}
    pending = [card_id]
    while pending:
        for row in newer.get(pending.pop(0), []):
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            if exclusion(row, day) is None:
                current.append(row["id"])
            elif has_ended(row, day):
                pending.append(row["id"])
    return current


def ended_notice(card: dict, index: list[dict], card_id: str, day: date) -> str:
    """What a direct read adds to the text of a card that `has_ended`."""
    how = "replaced" if card["status"] == "superseded" else "retired"
    current = replacements(index, card_id, day)
    # A project's card may replace a shared one there; the reader learns only of shared cards.
    kind = "card" if card_id.startswith(f"{CLIENTS}/") else "shared card"
    then = (f"Read instead: {', '.join(f'`{cid}`' for cid in current)}." if current
            else f"No current {kind} says that it replaces this one.")
    return f"This card is no longer current: it was {how}. {then}"
