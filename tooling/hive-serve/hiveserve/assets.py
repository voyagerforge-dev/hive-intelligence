"""External visual asset store for two-tier serving (`get_card` notice + `get_asset`).

Visual assets (flat diagrams, screenshots, floorplans, photos) live outside the corpus Git
repository under the optional `ASSETS_DIR` setting. Empty or unset `ASSETS_DIR` disables visual
asset serving cleanly with zero change to card responses.

Directory layout under `<ASSETS_DIR>`:

    <ASSETS_DIR>/held-back.txt                   optional global deny list (applies everywhere)
    <ASSETS_DIR>/shared/held-back.txt            optional shared deny list
    <ASSETS_DIR>/shared/<relative-path>          shared assets (addressed as `shared/<path>` or `<path>`)
    <ASSETS_DIR>/<relative-path>                 shared assets (addressed as `<path>`)
    <ASSETS_DIR>/clients/<client>/held-back.txt  optional per-client deny list
    <ASSETS_DIR>/clients/<client>/<relative-path> client-scoped assets (`clients/<client>/<path>`)

Security invariants enforced on every read and advertisement:
- Relative POSIX asset ids only; reject absolute paths, `..`, `.`, hidden dot-segments,
  backslashes, colons, control characters and null bytes.
- Every path segment must be spelled exactly as its directory lists it, so a case-insensitive
  filesystem cannot reach a file under a spelling the scope and deny-list checks do not match.
- Realpath containment: shared assets stay inside `<ASSETS_DIR>` and outside `clients/`;
  client-scoped assets stay inside `<ASSETS_DIR>/clients/<client>/` with no symlinked client
  directory.
- Held-back deny lists fail closed: an unreadable, broken-symlink or malformed `held-back.txt`
  blocks serving rather than failing open. Entries match by asset id, resolved relative path,
  filename, stem, SHA-256 hex digest or `pic-<12 hex>` content id.
- Allowed MIME types (`image/png`, `image/jpeg`, `image/webp`, `image/gif`) are verified from
  actual file magic bytes, never file extensions alone.
- Bounded file read up to `MAX_ASSET_BYTES` (5 MiB) on a regular file descriptor.
- Client scope isolation matches `resolver.py` and `records.py`: shared assets are readable with
  any or no `client`; `clients/<client>/...` requires an exact matching `client`.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_ASSET_BYTES = 5 * 1024 * 1024  # 5 MiB cap per visual asset
HELD_BACK_FILENAME = "held-back.txt"
ASSET_URI_PREFIX = "hive://assets/"
ALLOWED_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
_HEX_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
_PIC_ID = re.compile(r"^pic-[0-9a-fA-F]{12}$", re.IGNORECASE)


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


def require_assets_dir(assets_dir: object, setting: str = "ASSETS_DIR") -> Path | None:
    """Validate optional `ASSETS_DIR` at startup.

    Empty or unset returns None (visual asset serving disabled). A non-empty value that does
    not name an existing directory raises ValueError naming the setting.
    """
    if assets_dir is None:
        return None
    given = str(assets_dir).strip()
    if not given:
        return None
    path = Path(given).expanduser()
    if not path.is_dir():
        raise ValueError(
            f"{setting}={given} is not a directory (resolved to {path.resolve()}). "
            f"Set {setting} to an existing external asset directory, or leave it empty to "
            f"disable visual asset serving."
        )
    return path.resolve()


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
    """Validate and normalize a relative POSIX asset id.

    Returns `(normalized_id, parts, asset_client)`. `asset_client` is None for shared assets
    and `<client>` for `clients/<client>/<relative-path>` assets.
    """
    if not isinstance(asset_id, str):
        raise AssetError("Asset id must be a string.")
    raw = asset_id.strip()
    if not raw:
        raise AssetError("Asset id must not be empty.")
    if "\x00" in raw or "\\" in raw or any(ord(ch) < 32 for ch in raw):
        raise AssetError(f"Invalid asset id {asset_id!r}: contains forbidden characters.")
    if raw.startswith("/"):
        raise AssetError(f"Invalid asset id {asset_id!r}: absolute paths are not allowed.")
    parts = tuple(raw.split("/"))
    for segment in parts:
        if not segment or segment in (".", "..") or segment.startswith(".") or ":" in segment:
            raise AssetError(f"Invalid asset id {asset_id!r}: forbidden path segment.")
    if parts[-1] == HELD_BACK_FILENAME:
        raise AssetError(f"Invalid asset id {asset_id!r}: deny list files are not assets.")
    if parts[0] == "clients":
        if len(parts) < 3:
            raise AssetError(
                f"Invalid client asset id {asset_id!r}: expected 'clients/<client>/<path>'."
            )
        return raw, parts, parts[1]
    if parts[0] == "shared" and len(parts) < 2:
        raise AssetError(
            f"Invalid shared asset id {asset_id!r}: expected 'shared/<path>'."
        )
    return raw, parts, None


def _normalize_deny_token(token: str) -> str:
    cleaned = token.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if _PIC_ID.fullmatch(cleaned) or _HEX_SHA256.fullmatch(cleaned):
        return cleaned.lower()
    return cleaned


def _read_held_back_file(path: Path, assets_root: Path) -> set[str]:
    """Read one `held-back.txt` file, failing closed on any unreadable or malformed state."""
    if not os.path.lexists(path):
        return set()
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise AssetPolicyError(
            "Visual asset serving refused: held-back deny list could not be resolved."
        ) from exc
    if not resolved.is_relative_to(assets_root):
        raise AssetPolicyError(
            "Visual asset serving refused: held-back deny list escapes ASSETS_DIR."
        )
    try:
        with resolved.open("rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise AssetPolicyError(
                    "Visual asset serving refused: held-back deny list is not a regular file."
                )
            raw = handle.read()
    except AssetPolicyError:
        raise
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
        normalized = _normalize_deny_token(line)
        if not normalized:
            raise AssetPolicyError(
                f"Visual asset serving refused: empty held-back entry at line {lineno}."
            )
        entries.add(normalized)
    return entries


def _held_back_entries(assets_root: Path, asset_client: str | None) -> set[str]:
    entries = _read_held_back_file(assets_root / HELD_BACK_FILENAME, assets_root)
    if asset_client is None:
        shared_dir = assets_root / "shared"
        if os.path.lexists(shared_dir):
            try:
                resolved_shared = shared_dir.resolve(strict=True)
            except OSError as exc:
                raise AssetPolicyError(
                    "Visual asset serving refused: shared asset directory cannot be resolved."
                ) from exc
            if resolved_shared.is_relative_to(assets_root) and resolved_shared.is_dir():
                entries |= _read_held_back_file(resolved_shared / HELD_BACK_FILENAME, assets_root)
    else:
        clients_dir = assets_root / "clients"
        client_dir = clients_dir / asset_client
        # If the client directory is a valid owned folder, enforce its held-back list.
        if (os.path.lexists(client_dir)
                and clients_dir.is_dir() and clients_dir.resolve() == clients_dir
                and client_dir.is_dir() and client_dir.resolve() == client_dir):
            entries |= _read_held_back_file(client_dir / HELD_BACK_FILENAME, assets_root)
    return entries


def _candidate_tokens(asset_id: str, parts: tuple[str, ...], *,
                      resolved: Path | None = None, assets_root: Path | None = None,
                      asset_client: str | None = None, sha256: str | None = None) -> set[str]:
    tokens = {
        _normalize_deny_token(asset_id),
        _normalize_deny_token(parts[-1]),
        _normalize_deny_token(Path(parts[-1]).stem),
    }
    if asset_client is not None and len(parts) >= 3:
        tokens.add(_normalize_deny_token("/".join(parts[2:])))
    elif parts[0] == "shared" and len(parts) >= 2:
        tokens.add(_normalize_deny_token("/".join(parts[1:])))
    if resolved is not None and assets_root is not None:
        rel = resolved.relative_to(assets_root).as_posix()
        tokens.add(_normalize_deny_token(rel))
        tokens.add(_normalize_deny_token(resolved.name))
        tokens.add(_normalize_deny_token(resolved.stem))
        rel_parts = resolved.relative_to(assets_root).parts
        if asset_client is not None and len(rel_parts) >= 3 and rel_parts[0] == "clients":
            tokens.add(_normalize_deny_token("/".join(rel_parts[2:])))
        elif rel_parts and rel_parts[0] == "shared" and len(rel_parts) >= 2:
            tokens.add(_normalize_deny_token("/".join(rel_parts[1:])))
    if sha256 is not None:
        low = sha256.lower()
        tokens.add(low)
        tokens.add(f"pic-{low[:12]}")
    return tokens


def _spelled_as_listed(assets_root: Path, path: Path) -> bool:
    parent = assets_root
    for name in path.relative_to(assets_root).parts:
        try:
            if name not in os.listdir(parent):
                return False
        except OSError:
            return False
        parent /= name
    return True


def _resolve_asset_file(assets_root: Path, asset_id: str, parts: tuple[str, ...],
                        asset_client: str | None) -> Path:
    """Resolve `asset_id` to an existing file strictly inside its scope boundary."""
    if asset_client is not None:
        clients_dir = assets_root / "clients"
        client_dir = clients_dir / asset_client
        if not clients_dir.is_dir() or not client_dir.is_dir():
            raise AssetError(f"Asset {asset_id!r} was not found.")
        if clients_dir.resolve() != clients_dir or client_dir.resolve() != client_dir:
            raise AssetError(
                f"Invalid asset path {asset_id!r}: client asset directory escapes boundary."
            )
        candidate = client_dir.joinpath(*parts[2:])
        if not os.path.lexists(candidate):
            raise AssetError(f"Asset {asset_id!r} was not found.")
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise AssetError(f"Asset {asset_id!r} was not found.") from exc
        if not resolved.is_relative_to(client_dir) or resolved == client_dir:
            raise AssetError(
                f"Invalid asset path {asset_id!r}: path escapes client asset boundary."
            )
        if not (_spelled_as_listed(assets_root, candidate)
                and _spelled_as_listed(assets_root, resolved)):
            raise AssetError(f"Asset {asset_id!r} was not found.")
        return resolved

    # Shared asset: either `shared/<rel>` under `<ASSETS_DIR>/shared/`,
    # or `<rel>` checked at `<ASSETS_DIR>/<rel>` then `<ASSETS_DIR>/shared/<rel>`.
    if parts[0] == "shared":
        shared_dir = assets_root / "shared"
        if not shared_dir.is_dir():
            raise AssetError(f"Asset {asset_id!r} was not found.")
        resolved_shared = shared_dir.resolve()
        if (not resolved_shared.is_relative_to(assets_root)
                or resolved_shared == assets_root
                or resolved_shared.relative_to(assets_root).parts[0] == "clients"):
            raise AssetError(
                f"Invalid asset path {asset_id!r}: shared asset directory escapes boundary."
            )
        candidates = [(shared_dir.joinpath(*parts[1:]), resolved_shared)]
    else:
        candidates = [(assets_root.joinpath(*parts), assets_root)]
        shared_dir = assets_root / "shared"
        if shared_dir.is_dir():
            resolved_shared = shared_dir.resolve()
            if (resolved_shared.is_relative_to(assets_root)
                    and resolved_shared != assets_root
                    and resolved_shared.relative_to(assets_root).parts[0] != "clients"):
                candidates.append((shared_dir.joinpath(*parts), resolved_shared))

    for candidate, boundary in candidates:
        if not os.path.lexists(candidate) or not _spelled_as_listed(assets_root, candidate):
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise AssetError(
                f"Invalid asset path {asset_id!r}: broken or unreadable link."
            ) from exc
        if not resolved.is_relative_to(assets_root) or not resolved.is_relative_to(boundary):
            raise AssetError(
                f"Invalid asset path {asset_id!r}: path escapes asset store boundary."
            )
        if resolved == assets_root or resolved == boundary:
            raise AssetError(f"Asset {asset_id!r} was not found.")
        rel_parts = resolved.relative_to(assets_root).parts
        if rel_parts and rel_parts[0] == "clients":
            raise AssetError(
                f"Invalid asset path {asset_id!r}: shared asset path escapes into client scope."
            )
        if not _spelled_as_listed(assets_root, resolved):
            raise AssetError(f"Asset {asset_id!r} was not found.")
        return resolved

    raise AssetError(f"Asset {asset_id!r} was not found.")


def _read_bounded_file(resolved: Path, asset_id: str, max_bytes: int) -> bytes:
    try:
        with resolved.open("rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise AssetError(f"Asset {asset_id!r} is not a regular file.")
            if st.st_size > max_bytes:
                raise AssetError(
                    f"Asset {asset_id!r} exceeds the maximum allowed size of {max_bytes} bytes."
                )
            data = handle.read(max_bytes + 1)
    except AssetError:
        raise
    except IsADirectoryError as exc:
        raise AssetError(f"Asset {asset_id!r} is not a regular file.") from exc
    except OSError as exc:
        raise AssetError(f"Asset {asset_id!r} could not be read.") from exc
    if len(data) > max_bytes:
        raise AssetError(
            f"Asset {asset_id!r} exceeds the maximum allowed size of {max_bytes} bytes."
        )
    return data


def load_asset(assets_dir: object, asset_id: str, *, client: str | None = None,
               max_bytes: int = MAX_ASSET_BYTES) -> LoadedAsset:
    """Load and verify one visual asset from `assets_dir`."""
    assets_root = _assets_root(assets_dir)
    if assets_root is None:
        raise AssetError("Visual asset serving is disabled because ASSETS_DIR is not configured.")
    normalized_id, parts, asset_client = parse_asset_id(asset_id)

    # Enforce client scope isolation BEFORE touching disk.
    if asset_client is not None and client != asset_client:
        raise AssetError(
            f"Asset {normalized_id!r} is scoped to client {asset_client!r} and cannot be "
            f"accessed with client={client!r}."
        )

    held_back = _held_back_entries(assets_root, asset_client)
    if held_back & _candidate_tokens(normalized_id, parts, asset_client=asset_client):
        raise AssetError(f"Asset {normalized_id!r} is held back and cannot be served.")

    resolved = _resolve_asset_file(assets_root, normalized_id, parts, asset_client)
    if held_back & _candidate_tokens(
        normalized_id, parts, resolved=resolved, assets_root=assets_root, asset_client=asset_client
    ):
        raise AssetError(f"Asset {normalized_id!r} is held back and cannot be served.")

    data = _read_bounded_file(resolved, normalized_id, max_bytes)
    sha256 = hashlib.sha256(data).hexdigest()
    if held_back & _candidate_tokens(
        normalized_id, parts, resolved=resolved, assets_root=assets_root,
        asset_client=asset_client, sha256=sha256
    ):
        raise AssetError(f"Asset {normalized_id!r} is held back and cannot be served.")

    mime_type = detect_image_mime(data)
    if mime_type is None:
        raise AssetError(
            f"Asset {normalized_id!r} is not a supported raster image "
            f"(allowed: image/png, image/jpeg, image/webp, image/gif)."
        )

    return LoadedAsset(
        asset_id=normalized_id,
        mime_type=mime_type,
        size_bytes=len(data),
        sha256=sha256,
        data=data,
        client=asset_client,
    )


def load_shared_asset(assets_dir: object, asset_id: str, *,
                      max_bytes: int = MAX_ASSET_BYTES) -> LoadedAsset:
    """Load one shared (non-client) visual asset for the unscoped MCP resource URI."""
    assets_root = _assets_root(assets_dir)
    if assets_root is None:
        raise AssetError("Visual asset serving is disabled because ASSETS_DIR is not configured.")
    normalized_id, _, asset_client = parse_asset_id(asset_id)
    if asset_client is not None:
        raise AssetError(
            f"Client-scoped asset {normalized_id!r} cannot be accessed through the shared "
            f"asset resource URI; use get_asset with client."
        )
    return load_asset(assets_root, normalized_id, client=None, max_bytes=max_bytes)


def _strip_asset_uri(value: str) -> str:
    text = value.strip()
    if text.startswith(ASSET_URI_PREFIX):
        return text[len(ASSET_URI_PREFIX):]
    return text


def _looks_like_image_ref(value: str) -> bool:
    text = value.strip()
    if not text:
        return False
    if text.startswith(ASSET_URI_PREFIX):
        return True
    if "://" in text:
        return False
    return Path(text).suffix.lower() in _IMAGE_EXTENSIONS


def extract_card_asset_refs(frontmatter: dict[str, Any]) -> list[str]:
    """Discover visual asset references declared in a card's YAML frontmatter.

    Supports:
    - `assets:` list of asset id strings or mappings (`asset`, `id`, `path`, `resource`)
    - `sources:` mappings carrying `asset`, or an image `resource`/`path` (or `kind: asset`/`image` `ref`)
    """
    if not isinstance(frontmatter, dict):
        return []
    found: list[str] = []
    seen: set[str] = set()

    def add(raw: object) -> None:
        if not isinstance(raw, str):
            return
        candidate = _strip_asset_uri(raw)
        if candidate and candidate not in seen:
            seen.add(candidate)
            found.append(candidate)

    raw_assets = frontmatter.get("assets")
    if isinstance(raw_assets, str):
        add(raw_assets)
    elif isinstance(raw_assets, list):
        for item in raw_assets:
            if isinstance(item, str):
                add(item)
            elif isinstance(item, dict):
                for key in ("asset", "id", "path", "resource"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        add(val)
                        break

    raw_sources = frontmatter.get("sources")
    if isinstance(raw_sources, list):
        for entry in raw_sources:
            if not isinstance(entry, dict):
                continue
            explicit = entry.get("asset")
            if isinstance(explicit, str) and explicit.strip():
                add(explicit)
            for key in ("resource", "path"):
                val = entry.get(key)
                if isinstance(val, str) and _looks_like_image_ref(val):
                    add(val)
            if entry.get("kind") in ("asset", "image"):
                ref = entry.get("ref")
                if isinstance(ref, str) and ref.strip():
                    add(ref)

    return found


def available_card_assets(assets_dir: object, frontmatter: dict[str, Any], *,
                          client: str | None = None,
                          max_bytes: int = MAX_ASSET_BYTES) -> list[str]:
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
    refs = extract_card_asset_refs(frontmatter)
    if not refs:
        return []
    available: list[str] = []
    for ref in refs:
        try:
            loaded = load_asset(assets_root, ref, client=client, max_bytes=max_bytes)
        except AssetPolicyError:
            # Fail closed: if any applicable held-back deny list is unreadable/corrupt,
            # advertise no visual assets for this card.
            return []
        except AssetError:
            continue
        if loaded.asset_id not in available:
            available.append(loaded.asset_id)
    return available


def format_available_assets_notice(asset_ids: list[str]) -> str:
    """Format the lightweight plain-text notice appended to `get_card`."""
    lines = "\n".join(f"- {aid}" for aid in asset_ids)
    return f"Available visual assets (call get_asset to inspect):\n{lines}"
