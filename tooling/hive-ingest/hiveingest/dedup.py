"""Zero-dependency stdlib 64-bit SimHash + exact Jaccard cross-document near-duplicate detector.

Used during `hive-ingest scan` to flag exact and near-duplicate documents across folders without
mutating, excluding, or deleting any file in the ledger.
"""
from __future__ import annotations

import hashlib
import io
import logging
import math
import re
import zipfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree

from pypdf import PdfReader

from hiveingest.credentials import named_like_keys
from hiveingest.detect import PACKAGE_PART_BYTES
from hiveingest.document.pdf_clean import normalize_spaced_identifiers
from hiveingest.document.probe import decoded
from hiveingest.names import shown
from hiveingest.registry import AMBIGUOUS, CLAIMED

DEFAULT_THRESHOLD = 0.85
DEFAULT_SHINGLE_SIZE = 3
DEFAULT_MIN_TOKENS = 5
SCAN_DOC_FORMATS = frozenset({"docx", "pdf", "html", "markdown", "text", "json"})

_MAX_RAW_BYTES = 256 * 1024
_MAX_EXTRACTED_CHARS = 64 * 1024
_EXACT_PAIRWISE_LIMIT = 2_000
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_W_TEXT = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t"

# Precomputed +/-1 bit weights for each byte value 0..255 (LSB first).
_BYTE_WEIGHTS: tuple[tuple[int, ...], ...] = tuple(
    tuple(1 if (value >> bit) & 1 else -1 for bit in range(8)) for value in range(256)
)


@dataclass(frozen=True)
class DocumentSignature:
    """Compact fingerprint and shingle set of one scanned document."""

    doc_id: str
    simhash: int
    shingles: frozenset[str]
    token_count: int
    sha256: str | None = None


@dataclass(frozen=True)
class NearDuplicate:
    """One flagged near-duplicate pair verified by exact shingle Jaccard similarity."""

    left: str
    right: str
    jaccard: float
    hamming: int
    exact: bool


def tokenize(text: str) -> list[str]:
    """Deterministic lowercase alphanumeric tokens."""
    return _TOKEN_RE.findall(text.casefold())


def shingle_tokens(
    tokens: Sequence[str], *, shingle_size: int = DEFAULT_SHINGLE_SIZE
) -> frozenset[str]:
    """Build deterministic k-word shingles from `tokens`."""
    if shingle_size < 1:
        raise ValueError(f"shingle_size must be at least 1, got {shingle_size}")
    if len(tokens) < shingle_size:
        return frozenset([" ".join(tokens)]) if tokens else frozenset()
    if shingle_size == 1:
        return frozenset(tokens)
    return frozenset(
        " ".join(tokens[i : i + shingle_size]) for i in range(len(tokens) - shingle_size + 1)
    )


def simhash64(shingles: Iterable[str]) -> int:
    """Deterministic 64-bit SimHash over `shingles` using stdlib blake2b."""
    counts = [[0] * 256 for _ in range(8)]
    blake = hashlib.blake2b
    for shingle in shingles:
        digest = blake(shingle.encode("utf-8"), digest_size=8).digest()
        counts[0][digest[0]] += 1
        counts[1][digest[1]] += 1
        counts[2][digest[2]] += 1
        counts[3][digest[3]] += 1
        counts[4][digest[4]] += 1
        counts[5][digest[5]] += 1
        counts[6][digest[6]] += 1
        counts[7][digest[7]] += 1

    fingerprint = 0
    for byte_idx in range(8):
        bucket = counts[byte_idx]
        shift_base = (7 - byte_idx) * 8
        b0 = b1 = b2 = b3 = b4 = b5 = b6 = b7 = 0
        for value, freq in enumerate(bucket):
            if freq:
                weights = _BYTE_WEIGHTS[value]
                b0 += freq * weights[0]
                b1 += freq * weights[1]
                b2 += freq * weights[2]
                b3 += freq * weights[3]
                b4 += freq * weights[4]
                b5 += freq * weights[5]
                b6 += freq * weights[6]
                b7 += freq * weights[7]
        for bit_idx, total in enumerate((b0, b1, b2, b3, b4, b5, b6, b7)):
            if total > 0:
                fingerprint |= 1 << (shift_base + bit_idx)
    return fingerprint


def hamming_distance(left: int, right: int) -> int:
    """Number of differing bits between two 64-bit SimHash fingerprints."""
    return (left ^ right).bit_count()


def jaccard_similarity(left: frozenset[str], right: frozenset[str]) -> float:
    """Exact Jaccard similarity `|A ∩ B| / |A ∪ B|` between two shingle sets."""
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    if len(left) > len(right):
        left, right = right, left
    inter = len(left.intersection(right))
    union = len(left) + len(right) - inter
    return inter / union if union else 0.0


def hamming_threshold(jaccard_threshold: float) -> int:
    """Conservative 64-bit Hamming cutoff (~3.5 sigma above expected distance) for a Jaccard floor."""
    if jaccard_threshold >= 1.0:
        return 0
    min_cos = (2.0 * jaccard_threshold) / (1.0 + jaccard_threshold)
    prob = math.acos(min(1.0, max(0.0, min_cos))) / math.pi
    expected = 64.0 * prob
    stddev = math.sqrt(64.0 * prob * (1.0 - prob))
    return min(64, max(12, math.ceil(expected + 3.5 * stddev)))


def simhash_bands(fingerprint: int, *, bands: int = 8) -> tuple[int, ...]:
    """Split a 64-bit SimHash into `bands` equal-width integer chunks for LSH bucketing."""
    if bands < 1 or 64 % bands != 0:
        raise ValueError(f"bands must divide 64 evenly, got {bands}")
    width = 64 // bands
    mask = (1 << width) - 1
    return tuple((fingerprint >> (band * width)) & mask for band in range(bands))


def signature(
    doc_id: str,
    text: str,
    *,
    shingle_size: int = DEFAULT_SHINGLE_SIZE,
    min_tokens: int = DEFAULT_MIN_TOKENS,
    sha256: str | None = None,
) -> DocumentSignature | None:
    """Compute a `DocumentSignature` for `text`, or None when it has fewer than `min_tokens`."""
    tokens = tokenize(text)
    if len(tokens) < min_tokens:
        return None
    shingles = shingle_tokens(tokens, shingle_size=shingle_size)
    if not shingles:
        return None
    return DocumentSignature(
        doc_id=doc_id,
        simhash=simhash64(shingles),
        shingles=shingles,
        token_count=len(tokens),
        sha256=sha256,
    )


def _candidate_pairs(
    signatures: Sequence[DocumentSignature], *, max_hamming: int
) -> Iterator[tuple[int, int, int]]:
    """Yield `(i, j, hamming_distance)` pairs with `i < j` and `hamming <= max_hamming`."""
    count = len(signatures)
    hashes = [sig.simhash for sig in signatures]
    if count <= _EXACT_PAIRWISE_LIMIT or max_hamming >= 24:
        for i in range(count):
            hi = hashes[i]
            for j in range(i + 1, count):
                dist = (hi ^ hashes[j]).bit_count()
                if dist <= max_hamming:
                    yield i, j, dist
        return

    # For large collections (>2K docs), band the 64-bit fingerprint into 8x8-bit buckets.
    buckets: list[dict[int, list[int]]] = [{} for _ in range(8)]
    seen: set[tuple[int, int]] = set()
    for idx, fp in enumerate(hashes):
        for band, key in enumerate(simhash_bands(fp, bands=8)):
            peers = buckets[band].get(key)
            if peers:
                for prev in peers:
                    pair = (prev, idx)
                    if pair in seen:
                        continue
                    seen.add(pair)
                    dist = (hashes[prev] ^ fp).bit_count()
                    if dist <= max_hamming:
                        yield prev, idx, dist
            buckets[band].setdefault(key, []).append(idx)


def find_near_duplicates(
    signatures: Sequence[DocumentSignature],
    *,
    threshold: float = DEFAULT_THRESHOLD,
    max_hamming: int | None = None,
) -> list[NearDuplicate]:
    """Find all document pairs meeting `threshold` exact shingle Jaccard similarity."""
    if not (0.0 < threshold <= 1.0):
        raise ValueError(f"near-duplicate threshold must be in (0, 1], got {threshold}")
    if len(signatures) < 2:
        return []
    ordered = sorted(signatures, key=lambda sig: sig.doc_id)
    limit = hamming_threshold(threshold) if max_hamming is None else max_hamming
    if limit < 0 or limit > 64:
        raise ValueError(f"max_hamming must be between 0 and 64, got {limit}")

    found: list[NearDuplicate] = []
    for i, j, dist in _candidate_pairs(ordered, max_hamming=limit):
        left, right = ordered[i], ordered[j]
        if left.sha256 is not None and left.sha256 == right.sha256:
            found.append(NearDuplicate(left.doc_id, right.doc_id, 1.0, 0, True))
            continue
        len_l, len_r = len(left.shingles), len(right.shingles)
        small, big = (len_l, len_r) if len_l <= len_r else (len_r, len_l)
        if big == 0 or (small / big) < threshold:
            continue
        score = jaccard_similarity(left.shingles, right.shingles)
        if score >= threshold:
            found.append(NearDuplicate(left.doc_id, right.doc_id, score, dist, score == 1.0))

    found.sort(key=lambda item: (-item.jaccard, item.left, item.right))
    return found


class _HtmlText(HTMLParser):
    _HIDDEN = frozenset({"head", "script", "style", "template", "noscript", "svg"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._hidden = 0
        self.parts: list[str] = []
        self._chars = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._HIDDEN:
            self._hidden += 1
        elif tag == "body":
            self._hidden = 0

    def handle_endtag(self, tag: str) -> None:
        if tag in self._HIDDEN:
            self._hidden = max(0, self._hidden - 1)

    def handle_data(self, data: str) -> None:
        if self._hidden or self._chars >= _MAX_EXTRACTED_CHARS:
            return
        chunk = data.strip()
        if chunk:
            self.parts.append(chunk)
            self._chars += len(chunk)


def _read_bounded_bytes(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(_MAX_RAW_BYTES)


def _read_docx_text(path: Path) -> str | None:
    try:
        with zipfile.ZipFile(path) as archive:
            if "word/document.xml" not in archive.namelist():
                return None
            with archive.open("word/document.xml") as member:
                raw = member.read(PACKAGE_PART_BYTES + 1)
            if len(raw) > PACKAGE_PART_BYTES:
                return None
        root = ElementTree.fromstring(raw)
        parts: list[str] = []
        total = 0
        for node in root.iter(_W_TEXT):
            if node.text:
                parts.append(node.text)
                total += len(node.text)
                if total >= _MAX_EXTRACTED_CHARS:
                    break
        return " ".join(parts)
    except Exception:  # noqa: BLE001 - scan must never fail on quirky DOCX bytes
        return None


def _read_pdf_text(path: Path) -> str | None:
    log = logging.getLogger("pypdf")
    previous = log.level
    log.setLevel(logging.ERROR)
    try:
        with path.open("rb") as handle:
            reader = PdfReader(io.BytesIO(handle.read()))
            if reader.is_encrypted:
                reader.decrypt("")
            parts: list[str] = []
            total = 0
            for page in reader.pages:
                text = page.extract_text() or ""
                if text:
                    parts.append(text)
                    total += len(text)
                    if total >= _MAX_EXTRACTED_CHARS:
                        break
        return normalize_spaced_identifiers("\n".join(parts))
    except Exception:  # noqa: BLE001 - scan must never fail on quirky PDF bytes
        return None
    finally:
        log.setLevel(previous)


def read_scan_text(path: Path, fmt: str) -> str | None:
    """Read bounded plain text from a scanned document file for near-duplicate checks."""
    try:
        if fmt in ("text", "markdown", "json"):
            return decoded(_read_bounded_bytes(path))[:_MAX_EXTRACTED_CHARS]
        if fmt == "html":
            parser = _HtmlText()
            parser.feed(decoded(_read_bounded_bytes(path)))
            parser.close()
            return " ".join(parser.parts)[:_MAX_EXTRACTED_CHARS]
        if fmt == "docx":
            return _read_docx_text(path)
        if fmt == "pdf":
            return _read_pdf_text(path)
    except OSError:
        return None
    return None


def _eligible_entry(entry: Mapping[str, object]) -> bool:
    if entry.get("state") not in (CLAIMED, AMBIGUOUS):
        return False
    relative = str(entry.get("path") or "")
    if not relative or named_like_keys(relative):
        return False
    fmt = str(entry.get("format") or "")
    if fmt not in SCAN_DOC_FORMATS:
        return False
    handler = entry.get("handler")
    candidates = entry.get("candidates")
    return handler == "document" or (
        isinstance(candidates, (list, tuple)) and "document" in candidates
    )


def scan_near_duplicates(
    root: Path,
    entries: Sequence[Mapping[str, object]],
    *,
    threshold: float = DEFAULT_THRESHOLD,
    shingle_size: int = DEFAULT_SHINGLE_SIZE,
    min_tokens: int = DEFAULT_MIN_TOKENS,
) -> dict[str, object]:
    """Flag exact and near-duplicate document pairs across a scanned ingest folder."""
    if not (0.0 < threshold <= 1.0):
        raise ValueError(f"near-duplicate threshold must be in (0, 1], got {threshold}")
    signatures: list[DocumentSignature] = []
    for entry in entries:
        if not _eligible_entry(entry):
            continue
        relative = str(entry["path"])
        fmt = str(entry["format"])
        text = read_scan_text(root / relative, fmt)
        if not text:
            continue
        digest = entry.get("sha256")
        sig = signature(
            relative,
            text,
            shingle_size=shingle_size,
            min_tokens=min_tokens,
            sha256=str(digest) if isinstance(digest, str) else None,
        )
        if sig is not None:
            signatures.append(sig)

    pairs = find_near_duplicates(signatures, threshold=threshold)
    return {
        "threshold": threshold,
        "checked": len(signatures),
        "count": len(pairs),
        "pairs": [
            {
                "left": shown(pair.left),
                "right": shown(pair.right),
                "jaccard": round(pair.jaccard, 4),
                "hamming_distance": pair.hamming,
                "exact": pair.exact,
            }
            for pair in pairs
        ],
    }
