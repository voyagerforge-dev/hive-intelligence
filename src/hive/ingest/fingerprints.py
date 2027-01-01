"""Durable content fingerprints for cross-run decision reuse.

Uses only the Python standard library and Pillow (via `hive.ingest.images`). Every fingerprint is
deterministic across Python processes and stores only digests or counts, never raw passage text,
OCR prose or secrets.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from hive.ingest import images
from hive.ingest.bloat import rules as bloat_rules
from hive.ingest.document.text import collapse

# Conservative thresholds for near-identical matches.
PICTURE_DHASH_MAX_DISTANCE = 4
PASSAGE_MINHASH_BANDS = 64
PASSAGE_MINHASH_MAX_DISTANCE = 12
PASSAGE_MIN_NEAR_TOKENS = 8
PASSAGE_MIN_LENGTH_RATIO = 0.75

_TOKEN = re.compile(r"\w+", re.UNICODE)
_HEX16 = re.compile(r"^[0-9a-f]{16}$")
_MINHASH_HEX = re.compile(rf"^[0-9a-f]{{{PASSAGE_MINHASH_BANDS * 4}}}$")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _sha256_canonical(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _normalize_value(value: Any) -> Any:
    """Normalize nested structured inputs (collapse whitespace in strings, keep structure)."""
    if isinstance(value, str):
        return collapse(value)
    if isinstance(value, list | tuple):
        return [_normalize_value(item) for item in value]
    if isinstance(value, Mapping):
        return {str(k): _normalize_value(v) for k, v in sorted(value.items())}
    return value


def hamming_distance(first: str, second: str) -> int:
    """Bitwise Hamming distance between two 64-bit hex hashes (16 hex digits each)."""
    if not (_HEX16.fullmatch(first) and _HEX16.fullmatch(second)):
        raise ValueError("expected 16-digit lowercase hexadecimal 64-bit hashes")
    return (int(first, 16) ^ int(second, 16)).bit_count()


# -- pictures -------------------------------------------------------------------------------------

def picture_dhash(data: bytes) -> str | None:
    """Deterministic 64-bit perceptual difference hash of raster picture bytes, or None."""
    return images.dhash(data)


def picture_fingerprints(sha256: str, dhash: str | None = None) -> dict[str, Any]:
    """Fingerprints for a picture decision: exact SHA-256 and optional 64-bit perceptual dHash."""
    result: dict[str, Any] = {"exact": sha256}
    if dhash and _HEX16.fullmatch(dhash):
        result["perceptual"] = dhash
    return result


# -- boilerplate passages -------------------------------------------------------------------------

def passage_tokens(text: str) -> list[str]:
    """Normalized word tokens of a passage."""
    return _TOKEN.findall(text.casefold())


def passage_exact_hash(passage: str) -> str:
    """Normalized exact SHA-256 digest of a passage."""
    normalized = " ".join(passage_tokens(passage))
    return hashlib.sha256(f"bloat-exact-v1:{normalized}".encode()).hexdigest()


def passage_ident_digest(passage: str) -> str:
    """Digest of technical underscore identifiers in a passage, or empty string when none exist.

    Requiring an exact identifier-set match on near-matches keeps passages that name distinct
    technical fields or topics from colliding.
    """
    idents = sorted({item.casefold() for item in bloat_rules.IDENTIFIER.findall(passage)})
    if not idents:
        return ""
    return hashlib.sha256(_canonical_json(idents).encode("utf-8")).hexdigest()[:16]


def passage_minhash(passage: str) -> tuple[str | None, int]:
    """(64-band 16-bit MinHash hex signature over normalized 2-word shingles, token count).

    Returns (None, token_count) when the passage has fewer than `PASSAGE_MIN_NEAR_TOKENS` tokens,
    so short snippets match only on exact hash.
    """
    tokens = passage_tokens(passage)
    count = len(tokens)
    if count < PASSAGE_MIN_NEAR_TOKENS:
        return None, count
    shingles = {f"{tokens[i]} {tokens[i + 1]}" for i in range(count - 1)}
    parts: list[str] = []
    for band in range(PASSAGE_MINHASH_BANDS):
        prefix = f"{band}:".encode()
        smallest = min(
            int.from_bytes(
                hashlib.blake2b(prefix + shingle.encode("utf-8"), digest_size=2).digest(),
                "big",
            )
            for shingle in shingles
        )
        parts.append(f"{smallest:04x}")
    return "".join(parts), count


def bloat_fingerprints(passage: str, *, ref: str = "") -> dict[str, Any]:
    """Exact and conservative near-match fingerprints for a boilerplate passage."""
    near, token_count = passage_minhash(passage)
    result: dict[str, Any] = {"exact": passage_exact_hash(passage)}
    if ref:
        result["ref"] = ref
    if near is not None:
        result["near"] = near
        result["token_count"] = token_count
        result["ident_digest"] = passage_ident_digest(passage)
    return result


def bloat_near_distance(query: Mapping[str, Any], candidate: Mapping[str, Any]) -> int | None:
    """Count of differing MinHash bands (0..64) if all near-match guards pass, else None."""
    q_near, c_near = query.get("near"), candidate.get("near")
    if not (isinstance(q_near, str) and isinstance(c_near, str)):
        return None
    if not (_MINHASH_HEX.fullmatch(q_near) and _MINHASH_HEX.fullmatch(c_near)):
        return None
    q_tokens, c_tokens = query.get("token_count"), candidate.get("token_count")
    if not (isinstance(q_tokens, int) and isinstance(c_tokens, int)):
        return None
    if min(q_tokens, c_tokens) < PASSAGE_MIN_NEAR_TOKENS:
        return None
    if min(q_tokens, c_tokens) / max(q_tokens, c_tokens) < PASSAGE_MIN_LENGTH_RATIO:
        return None
    if str(query.get("ident_digest", "")) != str(candidate.get("ident_digest", "")):
        return None
    distance = sum(
        q_near[i:i + 4] != c_near[i:i + 4]
        for i in range(0, PASSAGE_MINHASH_BANDS * 4, 4)
    )
    return distance if distance <= PASSAGE_MINHASH_MAX_DISTANCE else None


# -- routing, sheet, placement, and diagram claims ------------------------------------------------

def handler_file_fingerprint(file_sha256: str, fmt: str, options: Sequence[str]) -> str:
    """Canonical fingerprint of a handler routing decision from file SHA-256, format and options."""
    return _sha256_canonical(["handler-file-v1", file_sha256, fmt, sorted(set(options))])


def handler_excerpt_fingerprint(state: Mapping[str, Any], options: Sequence[str]) -> str:
    """Canonical fingerprint of a handler routing decision from its path-free masked excerpt."""
    fmt = str(state.get("format", ""))
    content = {k: v for k, v in state.items() if k != "path"}
    return _sha256_canonical(
        ["handler-excerpt-v1", fmt, sorted(set(options)), _normalize_value(content)]
    )


def handler_fingerprints(
    options: Sequence[str],
    *,
    file_sha256: str | None = None,
    fmt: str = "",
    state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Fingerprints for a handler routing decision (file SHA-256 and/or path-free excerpt)."""
    file_fp = (
        handler_file_fingerprint(file_sha256, fmt, options)
        if file_sha256 and fmt
        else None
    )
    excerpt_fp = handler_excerpt_fingerprint(state, options) if state else None
    result: dict[str, Any] = {}
    if file_fp:
        result["exact"] = file_fp
        if excerpt_fp:
            result["excerpt"] = excerpt_fp
    elif excerpt_fp:
        result["exact"] = excerpt_fp
    return result


def sheet_fingerprints(
    kind: str,
    options: Sequence[str],
    state: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Canonical fingerprint for a `header-row` or `title-row` decision (path-free)."""
    if not state:
        return {}
    content = {k: v for k, v in state.items() if k != "path"}
    exact = _sha256_canonical(
        ["sheet-v1", kind, sorted(set(options)), _normalize_value(content)]
    )
    return {"exact": exact}


def placement_fingerprints(
    scope: str,
    options: Sequence[str],
    element: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Canonical fingerprint for a placement decision (scope, candidate set, and version-free
    element content). Returns empty dict when element is withheld."""
    if not element:
        return {}
    content = {k: v for k, v in element.items() if k != "record"}
    exact = _sha256_canonical(
        ["placement-v1", scope, sorted(set(options)), _normalize_value(content)]
    )
    return {"exact": exact}


def diagram_claim_fingerprints(
    kind: str,
    instructions: str,
    evidence: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Canonical fingerprint for a diagram `edge` or `text` review decision (path-free)."""
    if not instructions:
        return {}
    cleaned_evidence: dict[str, Any] = {}
    if evidence:
        for key, value in evidence.items():
            if key == "file":
                continue
            if key == "places" and isinstance(value, list):
                cleaned_evidence[key] = [
                    {pk: pv for pk, pv in place.items() if pk != "file"}
                    if isinstance(place, Mapping)
                    else place
                    for place in value
                ]
            else:
                cleaned_evidence[key] = value
    exact = _sha256_canonical(
        ["diagram-claim-v1", kind, collapse(instructions), _normalize_value(cleaned_evidence)]
    )
    return {"exact": exact}
