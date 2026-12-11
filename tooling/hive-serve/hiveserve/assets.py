"""External visual asset store for two-tier serving (`get_card` notice + `get_asset`).

Visual assets (flat diagrams, screenshots, floorplans, photos) live outside the corpus Git
repository under the optional `ASSETS_DIR` setting. Empty or unset `ASSETS_DIR` disables visual
asset serving cleanly with zero change to card responses.

Directory layout under `<ASSETS_DIR>`. Each asset has one id, its path below `<ASSETS_DIR>`:

    <ASSETS_DIR>/held-back.txt                    optional global deny list (applies everywhere)
    <ASSETS_DIR>/shared/held-back.txt             optional shared deny list
    <ASSETS_DIR>/shared/<relative-path>           shared assets (`shared/<path>`)
    <ASSETS_DIR>/clients/<client>/held-back.txt   optional per-client deny list
    <ASSETS_DIR>/clients/<client>/<relative-path> client-scoped assets (`clients/<client>/<path>`)

Security invariants enforced on every read and advertisement:
- Relative POSIX asset ids under `shared/` or `clients/<client>/` only; reject absolute paths,
  `..`, `.`, hidden dot-segments, backslashes, colons, `#`, control characters and null bytes.
- Realpath containment: an asset stays inside its own scope folder, and neither a scope folder
  nor `clients/` may be a symlink.
- Held-back deny lists fail closed: an unreadable, broken-symlink or malformed `held-back.txt`
  blocks serving rather than failing open. Entries match by asset id, filename, stem, SHA-256
  hex digest or `pic-<12 hex>` content id, ignoring letter case and Unicode normalization form.
- Allowed MIME types (`image/png`, `image/jpeg`, `image/webp`, `image/gif`) are verified from
  actual file magic bytes, never file extensions alone.
- Bounded file read up to `MAX_ASSET_BYTES` (3.75 MiB, 5 MiB once base64-encoded) on a regular
  file.
- Client scope isolation matches `resolver.py` and `records.py`: shared assets are readable with
  any or no `client`; `clients/<client>/...` requires an exact matching `client`.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

MAX_ASSET_BYTES = 3_932_160  # base64 of this is 5 MiB, the host's limit on an encoded image
HELD_BACK_FILENAME = "held-back.txt"
ALLOWED_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})


class AssetError(ValueError):
    """Base error for visual asset validation, scope, policy or loading refusals."""


class AssetPolicyError(AssetError):
    """Raised when a held-back deny list exists but cannot be read or parsed (fail closed)."""


@dataclass(frozen=True)
class LoadedAsset:
    """One verified visual asset loaded from `ASSETS_DIR`."""

    asset_id: str
    mime_type: str
    size_bytes: int
    sha256: str
    data: bytes
    client: str | None = None

    @property
    def base64_data(self) -> str:
        return base64.b64encode(self.data).decode("ascii")

    def metadata_json(self) -> str:
        payload: dict[str, Any] = {
            "asset_id": self.asset_id,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }
        if self.client is not None:
            payload["client"] = self.client
        return json.dumps(payload, ensure_ascii=False)


def require_assets_dir(assets_dir: object, setting: str = "ASSETS_DIR",
                       corpus_dirs: Mapping[str, object] | None = None) -> Path | None:
    """Validate optional `ASSETS_DIR` at startup.

    Empty or unset returns None (visual asset serving disabled). A non-empty value that does
    not name an existing directory, or that overlaps one of `corpus_dirs` (setting name to
    configured value, empty meaning off), raises ValueError naming the setting.
    """
    if assets_dir is None:
        return None
    given = str(assets_dir).strip()
    if not given:
        return None
    path = Path(given).expanduser()
    if not path.is_dir():
        raise ValueError(
            f"{setting}={given} is not a directory (resolved to {os.path.realpath(path)}). "
            f"Set {setting} to an existing external asset directory, or leave it empty to "
            f"disable visual asset serving."
        )
    root = path.resolve()
    for name, value in (corpus_dirs or {}).items():
        configured = str(value or "").strip()
        if not configured:
            continue
        corpus = Path(configured).expanduser().resolve()
        if root.is_relative_to(corpus) or corpus.is_relative_to(root):
            raise ValueError(
                f"{setting}={given} overlaps {name}={configured}. Set {setting} to a directory "
                f"outside the corpus, or leave it empty to disable visual asset serving."
            )
    return root


def _assets_root(assets_dir: object) -> Path | None:
    if isinstance(assets_dir, Path):
        if not assets_dir.is_dir():
            raise AssetError("Configured ASSETS_DIR is not a directory.")
        return assets_dir.resolve()
    return require_assets_dir(assets_dir)


def detect_image_mime(data: bytes) -> str | None:
    """Verify raster image format strictly from leading magic bytes.

    Only PNG, JPEG, WebP and GIF are allowed. SVG, HTML, PDF and arbitrary binaries return None.
    """
    if len(data) < 6:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def parse_asset_id(asset_id: str) -> tuple[str, tuple[str, ...], str | None]:
    """Validate a canonical asset id.

    Returns `(asset_id, parts, asset_client)`. `asset_client` is None for `shared/<path>` assets
    and `<client>` for `clients/<client>/<path>` assets.
    """
    if not isinstance(asset_id, str):
        raise AssetError("Asset id must be a string.")
    if not asset_id.strip():
        raise AssetError("Asset id must not be empty.")
    # `#` starts a comment in held-back.txt, so a name containing it could not be held back.
    if any(ch in "\\#" or ord(ch) < 32 for ch in asset_id):
        raise AssetError(f"Invalid asset id {asset_id!r}: contains forbidden characters.")
    if asset_id.startswith("/"):
        raise AssetError(f"Invalid asset id {asset_id!r}: absolute paths are not allowed.")
    parts = tuple(asset_id.split("/"))
    for segment in parts:
        if not segment or segment in (".", "..") or segment.startswith(".") or ":" in segment:
            raise AssetError(f"Invalid asset id {asset_id!r}: forbidden path segment.")
    if parts[-1] == HELD_BACK_FILENAME:
        raise AssetError(f"Invalid asset id {asset_id!r}: deny list files are not assets.")
    if parts[0] == "clients" and len(parts) >= 3:
        return asset_id, parts, parts[1]
    if parts[0] == "shared" and len(parts) >= 2:
        return asset_id, parts, None
    raise AssetError(
        f"Invalid asset id {asset_id!r}: expected 'shared/<path>' or 'clients/<client>/<path>'."
    )


def _normalize_deny_token(token: str) -> str:
    return unicodedata.normalize("NFD", token.casefold())


def _read_held_back_file(path: Path, assets_root: Path) -> frozenset[str]:
    """Read one `held-back.txt` file, failing closed on any unreadable or malformed state."""
    if not os.path.lexists(path):
        return frozenset()
    try:
        resolved = path.resolve(strict=True)
        st = resolved.stat()
    except (OSError, RuntimeError) as exc:  # RuntimeError: symlink loop on Python 3.12
        raise AssetPolicyError(
            "Visual asset serving refused: held-back deny list could not be resolved."
        ) from exc
    if not resolved.is_relative_to(assets_root):
        raise AssetPolicyError(
            "Visual asset serving refused: held-back deny list escapes ASSETS_DIR."
        )
    if not stat.S_ISREG(st.st_mode):
        raise AssetPolicyError(
            "Visual asset serving refused: held-back deny list is not a regular file."
        )
    return _parse_held_back(resolved, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


@lru_cache(maxsize=256)
def _parse_held_back(path: Path, mtime_ns: int, ctime_ns: int, size: int) -> frozenset[str]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise AssetPolicyError(
            "Visual asset serving refused: held-back deny list could not be read."
        ) from exc
    if b"\x00" in raw:
        raise AssetPolicyError(
            "Visual asset serving refused: held-back deny list contains binary data."
        )
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise AssetPolicyError(
            "Visual asset serving refused: held-back deny list is not valid UTF-8."
        ) from exc
    entries: set[str] = set()
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if any(ch.isspace() or ord(ch) < 32 for ch in line):
            raise AssetPolicyError(
                f"Visual asset serving refused: malformed held-back entry at line {lineno}."
            )
        entry = _normalize_deny_token(line)
        if "/" in entry and not entry.startswith(("shared/", "clients/")):
            raise AssetPolicyError(
                f"Visual asset serving refused: held-back path at line {lineno} is not an "
                f"asset id."
            )
        entries.add(entry)
    return frozenset(entries)


def _candidate_tokens(*asset_ids: str, sha256: str) -> set[str]:
    tokens = {sha256, f"pic-{sha256[:12]}"}
    for asset_id in asset_ids:
        path = PurePosixPath(asset_id)
        tokens.update((asset_id, path.name, path.stem))
    return {_normalize_deny_token(token) for token in tokens}


def _resolve_asset_file(assets_root: Path, asset_id: str, parts: tuple[str, ...],
                        scope_dir: Path, asset_client: str | None) -> Path:
    """Resolve `asset_id` to an existing file strictly inside its scope folder."""
    try:
        if asset_client is not None and asset_client not in os.listdir(assets_root / "clients"):
            raise AssetError(f"Asset {asset_id!r} was not found.")
        if scope_dir.resolve(strict=True) != scope_dir:
            raise AssetError(
                f"Invalid asset path {asset_id!r}: asset scope directory escapes boundary."
            )
        resolved = assets_root.joinpath(*parts).resolve(strict=True)
    except (OSError, RuntimeError) as exc:  # RuntimeError: symlink loop on Python 3.12
        raise AssetError(f"Asset {asset_id!r} was not found.") from exc
    if resolved == scope_dir or not resolved.is_relative_to(scope_dir):
        raise AssetError(f"Invalid asset path {asset_id!r}: path escapes asset scope boundary.")
    if "#" in resolved.relative_to(assets_root).as_posix():
        raise AssetError(f"Invalid asset path {asset_id!r}: link target contains '#'.")
    return resolved


def _locate_asset(assets_root: Path, asset_id: str,
                  client: str | None) -> tuple[Path, str | None, frozenset[str]]:
    """Apply scope and path rules; return the file, its client and the applicable deny list."""
    asset_id, parts, asset_client = parse_asset_id(asset_id)

    # Enforce client scope isolation BEFORE touching disk.
    if asset_client is not None and client != asset_client:
        raise AssetError(
            f"Asset {asset_id!r} is scoped to client {asset_client!r} and cannot be "
            f"accessed with client={client!r}."
        )

    scope_dir = assets_root.joinpath(*parts[:1 if asset_client is None else 2])
    resolved = _resolve_asset_file(assets_root, asset_id, parts, scope_dir, asset_client)
    held_back = (_read_held_back_file(assets_root / HELD_BACK_FILENAME, assets_root)
                 | _read_held_back_file(scope_dir / HELD_BACK_FILENAME, assets_root))
    return resolved, asset_client, held_back


def _verified_mime(assets_root: Path, asset_id: str, resolved: Path, held_back: frozenset[str],
                   sha256: str, mime_type: str | None) -> str:
    resolved_id = resolved.relative_to(assets_root).as_posix()
    if held_back & _candidate_tokens(asset_id, resolved_id, sha256=sha256):
        raise AssetError(f"Asset {asset_id!r} is held back and cannot be served.")
    if mime_type is None:
        raise AssetError(
            f"Asset {asset_id!r} is not a supported raster image "
            f"(allowed: image/png, image/jpeg, image/webp, image/gif)."
        )
    return mime_type


def _read_bounded_file(resolved: Path, asset_id: str) -> bytes:
    try:
        with resolved.open("rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise AssetError(f"Asset {asset_id!r} is not a regular file.")
            if st.st_size > MAX_ASSET_BYTES:
                raise AssetError(
                    f"Asset {asset_id!r} exceeds the maximum allowed size of "
                    f"{MAX_ASSET_BYTES} bytes."
                )
            data = handle.read(MAX_ASSET_BYTES + 1)
    except AssetError:
        raise
    except IsADirectoryError as exc:
        raise AssetError(f"Asset {asset_id!r} is not a regular file.") from exc
    except OSError as exc:
        raise AssetError(f"Asset {asset_id!r} could not be read.") from exc
    if len(data) > MAX_ASSET_BYTES:
        raise AssetError(
            f"Asset {asset_id!r} exceeds the maximum allowed size of {MAX_ASSET_BYTES} bytes."
        )
    return data


def load_asset(assets_dir: object, asset_id: str, *, client: str | None = None) -> LoadedAsset:
    """Load and verify one visual asset from `assets_dir`."""
    assets_root = _assets_root(assets_dir)
    if assets_root is None:
        raise AssetError("Visual asset serving is disabled because ASSETS_DIR is not configured.")
    resolved, asset_client, held_back = _locate_asset(assets_root, asset_id, client)
    data = _read_bounded_file(resolved, asset_id)
    sha256 = hashlib.sha256(data).hexdigest()
    mime_type = _verified_mime(
        assets_root, asset_id, resolved, held_back, sha256, detect_image_mime(data)
    )
    return LoadedAsset(
        asset_id=asset_id,
        mime_type=mime_type,
        size_bytes=len(data),
        sha256=sha256,
        data=data,
        client=asset_client,
    )


def extract_card_asset_refs(frontmatter: dict[str, Any]) -> list[str]:
    """Asset ids a card declares: strings in `assets:` and `asset` on `sources:` mappings."""
    if not isinstance(frontmatter, dict):
        return []
    assets = frontmatter.get("assets")
    sources = frontmatter.get("sources")
    refs = list(assets) if isinstance(assets, list) else []
    if isinstance(sources, list):
        refs += [entry.get("asset") for entry in sources if isinstance(entry, dict)]
    return list(dict.fromkeys(ref for ref in refs if isinstance(ref, str)))


@lru_cache(maxsize=1024)
def _image_digest(path: Path, mtime_ns: int, ctime_ns: int, size: int) -> tuple[str, str | None]:
    data = _read_bounded_file(path, path.name)
    return hashlib.sha256(data).hexdigest(), detect_image_mime(data)


def _require_available(assets_root: Path, asset_id: str, client: str | None) -> None:
    """Refuse what `load_asset` would refuse, without re-reading an unchanged image."""
    resolved, _, held_back = _locate_asset(assets_root, asset_id, client)
    st = resolved.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_ASSET_BYTES:
        raise AssetError(f"Asset {asset_id!r} is not a servable file.")
    sha256, mime_type = _image_digest(resolved, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    _verified_mime(assets_root, asset_id, resolved, held_back, sha256, mime_type)


def available_card_assets(assets_dir: object, frontmatter: dict[str, Any], *,
                          client: str | None = None) -> list[str]:
    """Return available, in-scope, non-held-back, verified visual asset ids for a card.

    Returns an empty list when `assets_dir` is unset, when no asset references validate, or
    when a held-back deny list cannot be read (fail closed: never advertise unverified assets).
    """
    try:
        assets_root = _assets_root(assets_dir)
    except (AssetError, ValueError):
        return []
    if assets_root is None:
        return []
    available: list[str] = []
    for ref in extract_card_asset_refs(frontmatter):
        try:
            _require_available(assets_root, ref, client)
        except AssetPolicyError:
            # Fail closed: if any applicable held-back deny list is unreadable/corrupt,
            # advertise no visual assets for this card.
            return []
        except (AssetError, OSError):
            continue
        available.append(ref)
    return available


def format_available_assets_notice(asset_ids: list[str]) -> str:
    """Format the lightweight plain-text notice appended to `get_card`."""
    lines = "\n".join(f"- {aid}" for aid in asset_ids)
    return f"Available visual assets (call get_asset to inspect):\n{lines}"
