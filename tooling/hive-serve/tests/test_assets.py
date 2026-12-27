"""Tests for two-tier visual asset serving (`get_card` notice and `get_asset`)."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import struct
import sys
import unicodedata
import zlib
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent

from hiveserve import metrics, tools
from hiveserve.assets import (
    AssetError,
    AssetPolicyError,
    available_card_assets,
    detect_image_mime,
    extract_card_asset_refs,
    load_asset,
    require_assets_dir,
)
from hiveserve.config import Settings
from hiveserve.mcp_app import build_mcp

# --------------------------------------------------------------------------
# Synthetic minimal valid raster image payloads (no external fixtures needed)
# --------------------------------------------------------------------------

def _png_bytes(payload: bytes = b"\x00\x00\x00\x00") -> bytes:
    """Minimal syntactically valid 1x1 PNG with customizable trailing comment bytes."""
    def _chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(payload)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


PNG_A = _png_bytes(b"\x00\x01\x02\x03")
PNG_B = _png_bytes(b"\x00\x09\x08\x07")
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
WEBP_BYTES = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00\x30\x01\x00\x9d\x01\x2a\x01\x00\x01\x00\x00\x00"
GIF89_BYTES = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
GIF87_BYTES = b"GIF87a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _hiveserve() -> str:
    exe = shutil.which("hiveserve", path=str(Path(sys.executable).parent))
    assert exe, "hiveserve console script is not installed in this environment"
    return exe


def _over_stdio(tmp_path: Path, env: dict[str, str], session_fn):
    params = StdioServerParameters(
        command=_hiveserve(), args=["serve", "--stdio"], env=env, cwd=str(tmp_path)
    )

    async def run():
        with anyio.fail_after(60):
            async with stdio_client(params) as (read, write), \
                    ClientSession(read, write) as session:
                await session.initialize()
                return await session_fn(session)

    return anyio.run(run)


# --------------------------------------------------------------------------
# Configuration & startup validation
# --------------------------------------------------------------------------

def test_require_assets_dir_empty_is_disabled_and_invalid_refuses(tmp_path):
    assert require_assets_dir("") is None
    assert require_assets_dir("   ") is None
    assert require_assets_dir(None) is None

    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    assert require_assets_dir(str(assets_dir)) == assets_dir.resolve()

    missing = tmp_path / "missing"
    with pytest.raises(ValueError, match="ASSETS_DIR"):
        require_assets_dir(str(missing))

    not_a_dir = _write(tmp_path / "file.txt", b"hello")
    with pytest.raises(ValueError, match="ASSETS_DIR"):
        require_assets_dir(str(not_a_dir))


def test_build_mcp_refuses_invalid_assets_dir_and_allows_empty(tmp_path):
    concepts = tmp_path / "concepts"
    concepts.mkdir()
    assert build_mcp(
        Settings(_env_file=None, tool_profile="retrieval",
                 concepts_dir=str(concepts), assets_dir=""),
        None,
    )
    with pytest.raises(SystemExit) as exc:
        build_mcp(
            Settings(_env_file=None, tool_profile="retrieval",
                     concepts_dir=str(concepts), assets_dir=str(tmp_path / "nope")),
            None,
        )
    assert "ASSETS_DIR" in str(exc.value)


@pytest.mark.parametrize("setting", ["CONCEPTS_DIR", "CLIENTS_DIR", "RECORDS_DIR"])
@pytest.mark.parametrize("assets_at", ["equal", "inside", "contains"])
def test_build_mcp_refuses_assets_dir_overlapping_the_corpus(tmp_path, setting, assets_at):
    corpus = tmp_path / "corpus"
    dirs = {name: corpus / name.lower() for name in ("CONCEPTS_DIR", "CLIENTS_DIR")}
    dirs["RECORDS_DIR"] = corpus / "records_dir"
    shutil.copytree(Path(__file__).parent / "fixtures" / "records" / "shared",
                    dirs["RECORDS_DIR"])
    dirs["CONCEPTS_DIR"].mkdir()
    dirs["CLIENTS_DIR"].mkdir()
    assets_dir = {
        "equal": dirs[setting],
        "inside": dirs[setting] / "images",
        "contains": corpus,
    }[assets_at]
    assets_dir.mkdir(exist_ok=True)
    configured = {name.lower(): str(path) for name, path in dirs.items() if name == setting}
    configured.setdefault("concepts_dir", str(tmp_path / "elsewhere"))
    (tmp_path / "elsewhere").mkdir()

    with pytest.raises(SystemExit, match=f"ASSETS_DIR.*overlaps {setting}"):
        build_mcp(
            Settings(_env_file=None, tool_profile="retrieval", assets_dir=str(assets_dir),
                     **configured),
            None,
        )


def test_build_mcp_allows_assets_dir_beside_the_corpus_with_client_memory_off(
    tmp_path, monkeypatch
):
    (tmp_path / "concepts").mkdir()
    (tmp_path / "assets").mkdir()
    monkeypatch.chdir(tmp_path)
    assert build_mcp(
        Settings(_env_file=None, tool_profile="retrieval", concepts_dir="concepts",
                 assets_dir="assets", clients_dir="", records_dir=""),
        None,
    )


# --------------------------------------------------------------------------
# Magic-byte MIME verification & size cap
# --------------------------------------------------------------------------

@pytest.mark.parametrize("name,data,expected_mime", [
    ("shared/diagrams/arch.png", PNG_A, "image/png"),
    ("shared/photos/bench.jpg", JPEG_BYTES, "image/jpeg"),
    ("shared/screens/ui.webp", WEBP_BYTES, "image/webp"),
    ("shared/anim/flow.gif", GIF89_BYTES, "image/gif"),
    ("shared/anim/legacy.gif", GIF87_BYTES, "image/gif"),
    ("shared/pic-0123456789ab", PNG_A, "image/png"),          # extensionless verified by magic bytes
    ("shared/misnamed.jpg", PNG_A, "image/png"),              # magic bytes beat file extension
])
def test_supported_raster_images_verified_from_magic_bytes(tmp_path, name, data, expected_mime):
    _write(tmp_path / name, data)
    loaded = load_asset(tmp_path, name)
    assert loaded.mime_type == expected_mime
    assert loaded.data == data
    assert loaded.size_bytes == len(data)
    assert loaded.sha256 == hashlib.sha256(data).hexdigest()
    assert base64.b64decode(loaded.base64_data) == data


@pytest.mark.parametrize("name,payload", [
    ("shared/vector.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script>x</script></svg>'),
    ("shared/disguised-svg.png", b"<svg><rect width='10' height='10'/></svg>"),
    ("shared/disguised-html.png", b"<!DOCTYPE html><html><body>hi</body></html>"),
    ("shared/doc.pdf", b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n"),
    ("shared/archive.png", b"PK\x03\x04\x14\x00\x00\x00"),
    ("shared/plain.png", b"just some plain text bytes"),
    ("shared/empty.png", b""),
    ("shared/short.png", b"\x89PNG"),
])
def test_non_raster_and_disguised_files_are_rejected(tmp_path, name, payload):
    assert detect_image_mime(payload) is None
    _write(tmp_path / name, payload)
    with pytest.raises(AssetError, match="not a supported raster image"):
        load_asset(tmp_path, name)


@pytest.mark.parametrize("size, served", [(3_932_160, True), (3_932_161, False)])
def test_size_cap_keeps_the_base64_image_within_5_mib(tmp_path, size, served):
    concepts = tmp_path / "concepts"
    assets_dir = tmp_path / "assets"
    _write(assets_dir / "shared/large.png", PNG_A.ljust(size, b"\0"))
    (concepts / "widget").mkdir(parents=True)
    (concepts / "widget/large.md").write_text(
        "---\ntitle: Large\nassets:\n  - shared/large.png\n---\n\nBody.\n", encoding="utf-8"
    )
    mcp = build_mcp(
        Settings(_env_file=None, tool_profile="retrieval",
                 concepts_dir=str(concepts), assets_dir=str(assets_dir)),
        None,
    )

    def get_asset():
        return anyio.run(lambda: mcp.call_tool("get_asset", {"asset_id": "shared/large.png"}))

    card = tools.get_card_text(concepts, "widget/large", assets_dir=assets_dir)
    assert ("Available visual assets" in card) is served
    if served:
        assert len(get_asset().content[1].data) <= 5_242_880
    else:
        with pytest.raises(ToolError, match="maximum allowed size"):
            get_asset()


# --------------------------------------------------------------------------
# Addressing, path traversal & symlink escape prevention
# --------------------------------------------------------------------------

def test_shared_assets_resolve_with_or_without_a_client(tmp_path):
    _write(tmp_path / "shared/nested/flow.webp", WEBP_BYTES)

    for client in (None, "alpha"):
        loaded = load_asset(tmp_path, "shared/nested/flow.webp", client=client)
        assert loaded.data == WEBP_BYTES and loaded.client is None


@pytest.mark.parametrize(
    "asset_id",
    [
        "root-diagram.png",
        "nested/flow.png",
        "Shared/nested/flow.png",
        "Clients/alpha/secret.png",
        " shared/nested/flow.png",
    ],
)
def test_only_the_canonical_id_reaches_a_file(tmp_path, asset_id):
    _write(tmp_path / asset_id, PNG_A)
    _write(tmp_path / "shared/nested/flow.png", PNG_A)

    with pytest.raises(AssetError, match="expected 'shared/<path>'"):
        load_asset(tmp_path, asset_id)


@pytest.mark.parametrize("bad_id", [
    "",
    "   ",
    "/etc/passwd",
    "/shared/pic.png",
    "../outside.png",
    "shared/../../outside.png",
    "clients/alpha/../beta/pic.png",
    "./pic.png",
    "shared/.hidden.png",
    ".env",
    "shared\\pic.png",
    "..\\outside.png",
    "shared/pic.png\x00.png",
    "shared/pic\n.png",
    "C:/pic.png",
    "file:pic.png",
    "shared//pic.png",
    "shared/pic.png/",
    "shared",
    "clients",
    "clients/alpha",
    "held-back.txt",
    "shared/held-back.txt",
    "clients/alpha/held-back.txt",
])
def test_invalid_and_traversal_asset_ids_are_rejected(tmp_path, bad_id):
    with pytest.raises(AssetError):
        load_asset(tmp_path, bad_id, client="alpha")


def test_symlink_escapes_and_cross_scope_symlinks_are_rejected(tmp_path):
    assets_dir = tmp_path / "assets"
    outside = _write(tmp_path / "outside.png", PNG_A)
    _write(assets_dir / "clients/alpha/secret.png", PNG_A)
    _write(assets_dir / "clients/beta/other.png", PNG_B)
    (assets_dir / "shared").mkdir(parents=True)

    # Symlink escaping ASSETS_DIR
    (assets_dir / "shared/escape.png").symlink_to(outside)
    with pytest.raises(AssetError, match="escapes"):
        load_asset(assets_dir, "shared/escape.png")

    # Symlink in shared/ pointing into clients/alpha/ (cross-scope escape!)
    (assets_dir / "shared/cross-scope.png").symlink_to(assets_dir / "clients/alpha/secret.png")
    with pytest.raises(AssetError, match="escapes"):
        load_asset(assets_dir, "shared/cross-scope.png")

    # Symlink inside clients/alpha/ pointing to clients/beta/
    (assets_dir / "clients/alpha/steal.png").symlink_to(assets_dir / "clients/beta/other.png")
    with pytest.raises(AssetError, match="escapes"):
        load_asset(assets_dir, "clients/alpha/steal.png", client="alpha")

    # Symlinked client directory (clients/gamma -> clients/alpha)
    (assets_dir / "clients/gamma").symlink_to(assets_dir / "clients/alpha")
    with pytest.raises(AssetError, match="escapes"):
        load_asset(assets_dir, "clients/gamma/secret.png", client="gamma")

    # Symlinked shared directory
    (assets_dir / "elsewhere").mkdir()
    _write(assets_dir / "elsewhere/real.png", PNG_A)
    (assets_dir / "shared").rename(assets_dir / "moved")
    (assets_dir / "shared").symlink_to(assets_dir / "elsewhere")
    with pytest.raises(AssetError, match="escapes"):
        load_asset(assets_dir, "shared/real.png")
    (assets_dir / "shared").unlink()
    (assets_dir / "moved").rename(assets_dir / "shared")

    # Broken symlink
    (assets_dir / "shared/broken.png").symlink_to(tmp_path / "does-not-exist.png")
    with pytest.raises(AssetError):
        load_asset(assets_dir, "shared/broken.png")

    # Directory path instead of regular file
    (assets_dir / "shared/folder").mkdir()
    with pytest.raises(AssetError, match="not a regular file"):
        load_asset(assets_dir, "shared/folder")


def test_client_folder_spelled_differently_on_disk_is_refused(tmp_path, monkeypatch):
    _write(tmp_path / "clients/ALPHA/open.png", PNG_A)
    assert load_asset(tmp_path, "clients/ALPHA/open.png", client="ALPHA").data == PNG_A

    real_listdir = os.listdir
    monkeypatch.setattr(os, "listdir", lambda path: [n.lower() for n in real_listdir(path)])
    with pytest.raises(AssetError, match="was not found"):
        load_asset(tmp_path, "clients/ALPHA/open.png", client="ALPHA")


@pytest.mark.parametrize(
    "entry, on_disk",
    [
        ("secret.png", "shared/diagrams/SECRET.png"),
        ("shared/diagrams/secret.png", "shared/Diagrams/secret.png"),
        ("Secret", "shared/secret.png"),
        (unicodedata.normalize("NFC", "plan-é.png"),
         "shared/" + unicodedata.normalize("NFD", "plan-é.png")),
    ],
)
def test_held_back_matching_ignores_case_and_unicode_form(tmp_path, entry, on_disk):
    _write(tmp_path / on_disk, PNG_A)
    (tmp_path / "held-back.txt").write_text(f"{entry}\n", encoding="utf-8")

    with pytest.raises(AssetError, match="held back"):
        load_asset(tmp_path, on_disk)


def test_held_back_blocks_by_pic_id_sha256_path_and_per_client(tmp_path):
    sha_a = hashlib.sha256(PNG_A).hexdigest()
    pic_a = f"pic-{sha_a[:12]}"
    sha_b = hashlib.sha256(PNG_B).hexdigest()

    # Renamed file whose content hash matches `pic-<12 hex>` in root held-back.txt
    _write(tmp_path / "shared/renamed-credential.png", PNG_A)
    # Normal JPEG blocked by full sha256
    _write(tmp_path / "shared/full-hash-blocked.jpg", JPEG_BYTES)
    sha_jpg = hashlib.sha256(JPEG_BYTES).hexdigest()
    # Allowed shared image
    _write(tmp_path / "shared/safe.webp", WEBP_BYTES)
    # Client assets
    _write(tmp_path / "clients/alpha/screen.png", PNG_B)
    _write(tmp_path / "clients/alpha/ok.gif", GIF89_BYTES)
    _write(tmp_path / "clients/beta/screen.png", PNG_B)

    (tmp_path / "held-back.txt").write_text(
        f"\n# Credential images held back at ingest\n"
        f"{pic_a.upper()}  # inline comment\n"
        f"{sha_jpg}\n",
        encoding="utf-8-sig",
    )
    (tmp_path / "clients/alpha/held-back.txt").write_text(
        "# Client alpha deny list\nscreen.png\n",
        encoding="utf-8",
    )

    with pytest.raises(AssetError, match="held back"):
        load_asset(tmp_path, "shared/renamed-credential.png")
    with pytest.raises(AssetError, match="held back"):
        load_asset(tmp_path, "shared/full-hash-blocked.jpg")

    # Unlisted shared asset still serves
    assert load_asset(tmp_path, "shared/safe.webp").mime_type == "image/webp"

    # Per-client deny list blocks alpha's screen.png, allows alpha's ok.gif and beta's screen.png
    with pytest.raises(AssetError, match="held back"):
        load_asset(tmp_path, "clients/alpha/screen.png", client="alpha")
    assert load_asset(tmp_path, "clients/alpha/ok.gif", client="alpha").mime_type == "image/gif"
    assert load_asset(tmp_path, "clients/beta/screen.png", client="beta").sha256 == sha_b


def test_held_back_also_matches_stem_and_shared_subdir_deny_list(tmp_path):
    _write(tmp_path / "shared/diagrams/pic-abcdef012345.png", PNG_A)
    (tmp_path / "shared/held-back.txt").write_text("pic-abcdef012345\n", encoding="utf-8")
    with pytest.raises(AssetError, match="held back"):
        load_asset(tmp_path, "shared/diagrams/pic-abcdef012345.png")


def test_a_name_the_deny_list_cannot_spell_is_never_served(tmp_path):
    # `#` starts a comment in held-back.txt, so no entry can name such a file.
    _write(tmp_path / "shared/login#prod.png", PNG_A)
    (tmp_path / "shared/alias.png").symlink_to("login#prod.png")
    (tmp_path / "held-back.txt").write_text("login#prod.png\n", encoding="utf-8")
    refs = ["shared/login#prod.png", "shared/alias.png"]

    for ref in refs:
        with pytest.raises(AssetError):
            load_asset(tmp_path, ref)
    assert available_card_assets(tmp_path, {"assets": refs}) == []


def test_symlink_loop_is_refused_without_disclosing_host_paths(tmp_path):
    _write(tmp_path / "shared/ok.png", PNG_A)
    (tmp_path / "shared/loop.png").symlink_to("loop.png")
    card = {"assets": ["shared/ok.png", "shared/loop.png"]}

    with pytest.raises(AssetError) as asset_loop:
        load_asset(tmp_path, "shared/loop.png")
    assert str(tmp_path) not in str(asset_loop.value)
    assert available_card_assets(tmp_path, card) == ["shared/ok.png"]

    (tmp_path / "held-back.txt").symlink_to("held-back.txt")
    with pytest.raises(AssetPolicyError) as deny_loop:
        load_asset(tmp_path, "shared/ok.png")
    assert str(tmp_path) not in str(deny_loop.value)
    assert available_card_assets(tmp_path, card) == []

    (tmp_path / "assets").symlink_to("assets")
    with pytest.raises(ValueError, match="ASSETS_DIR=.*not a directory"):
        require_assets_dir(tmp_path / "assets")


@pytest.mark.parametrize("case", [
    "invalid-utf8",
    "null-byte",
    "multi-token-line",
    "broken-symlink",
    "symlink-escape",
    "is-directory",
    "path-that-is-not-an-asset-id",
])
def test_held_back_fails_closed_when_unreadable_or_malformed(tmp_path, case):
    assets_dir = tmp_path / "assets"
    _write(assets_dir / "shared/ok.png", PNG_A)
    hb = assets_dir / "held-back.txt"

    if case == "invalid-utf8":
        hb.write_bytes(b"\xff\xfe\xfd\n")
    elif case == "null-byte":
        hb.write_bytes(b"pic-000000000000\x00\n")
    elif case == "multi-token-line":
        hb.write_text("pic-111111111111 pic-222222222222\n", encoding="utf-8")
    elif case == "broken-symlink":
        hb.symlink_to(tmp_path / "gone-held-back.txt")
    elif case == "symlink-escape":
        outside = tmp_path / "outside-hb.txt"
        outside.write_text("", encoding="utf-8")
        hb.symlink_to(outside)
    elif case == "is-directory":
        hb.mkdir()
    elif case == "path-that-is-not-an-asset-id":
        hb.write_text("diagrams/ok.png\n", encoding="utf-8")

    with pytest.raises(AssetPolicyError, match="held-back"):
        load_asset(assets_dir, "shared/ok.png")


def test_held_back_fails_closed_on_permission_error(tmp_path):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses chmod 0o000")
    _write(tmp_path / "shared/ok.png", PNG_A)
    hb = tmp_path / "held-back.txt"
    hb.write_text("pic-111111111111\n", encoding="utf-8")
    hb.chmod(0o000)
    try:
        with pytest.raises(AssetPolicyError, match="held-back"):
            load_asset(tmp_path, "shared/ok.png")
    finally:
        hb.chmod(0o600)


# --------------------------------------------------------------------------
# Client scope isolation
# --------------------------------------------------------------------------

def test_client_scope_isolation_for_get_asset(tmp_path):
    _write(tmp_path / "clients/alpha/floorplan.png", PNG_A)

    loaded = load_asset(tmp_path, "clients/alpha/floorplan.png", client="alpha")
    assert loaded.client == "alpha" and loaded.data == PNG_A

    # Missing client or wrong client refused cleanly
    with pytest.raises(AssetError, match="scoped to client"):
        load_asset(tmp_path, "clients/alpha/floorplan.png", client=None)
    with pytest.raises(AssetError, match="scoped to client"):
        load_asset(tmp_path, "clients/alpha/floorplan.png", client="beta")
    # Even non-existent client asset refuses scope BEFORE touching disk
    with pytest.raises(AssetError, match="scoped to client"):
        load_asset(tmp_path, "clients/alpha/nonexistent.png", client="beta")


# --------------------------------------------------------------------------
# Tier 1 (`get_card`) frontmatter discovery and text-only notice
# --------------------------------------------------------------------------

def test_extract_card_asset_refs_reads_only_the_documented_fields():
    fm = {
        "assets": ["shared/bench.png", {"asset": "shared/mapping.png"}],
        "sources": [
            {"kind": "diagram", "asset": "shared/flow.gif"},
            {"kind": "diagram", "asset": "shared/bench.png"},
            {"kind": "figure", "path": "shared/path.png"},
            {"kind": "image", "resource": "shared/resource.webp"},
            {"kind": "asset", "ref": "shared/ref.png"},
        ],
    }
    assert extract_card_asset_refs(fm) == ["shared/bench.png", "shared/flow.gif"]
    assert extract_card_asset_refs({"assets": "shared/bare-string.png"}) == []


def test_get_card_notice_follows_changes_to_images_and_held_back(tmp_path, monkeypatch):
    concepts = tmp_path / "concepts"
    assets_dir = tmp_path / "assets"
    image = _write(assets_dir / "shared/bench.png", PNG_A)
    (concepts / "widget").mkdir(parents=True)
    (concepts / "widget/bench.md").write_text(
        "---\ntitle: Bench\nassets:\n  - shared/bench.png\n---\n\nBody.\n", encoding="utf-8"
    )

    hashed = []
    real_sha256 = hashlib.sha256
    monkeypatch.setattr(
        hashlib, "sha256", lambda data=b"": hashed.append(data) or real_sha256(data)
    )

    def advertised() -> bool:
        text = tools.get_card_text(concepts, "widget/bench", assets_dir=assets_dir)
        return "Available visual assets" in text

    assert advertised() and advertised()
    assert hashed == [PNG_A]

    image.write_bytes(b"no longer an image")
    assert not advertised()
    image.write_bytes(PNG_B)
    assert advertised()

    deny = assets_dir / "shared/held-back.txt"
    deny.write_text("bench.png\n", encoding="utf-8")
    assert not advertised()
    deny.write_text("some-other-file.png\n", encoding="utf-8")
    assert advertised()


def test_get_card_text_is_byte_identical_when_assets_dir_unset_or_no_available_assets(tmp_path):
    concepts = tmp_path / "concepts"
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    _write(assets_dir / "shared/bench.png", PNG_A)

    card_with_asset = (
        "---\n"
        "title: Bench Layout\n"
        "description: Layout overview\n"
        "assets:\n"
        "  - shared/bench.png\n"
        "---\n\n"
        "Text body.\n"
    )
    card_without_asset = (
        "---\n"
        "title: Plain Card\n"
        "description: No visual assets\n"
        "sources:\n"
        "  - kind: document\n"
        "    ref: manual.md\n"
        "---\n\n"
        "Plain body.\n"
    )
    (concepts / "widget").mkdir(parents=True)
    (concepts / "widget/bench.md").write_text(card_with_asset, encoding="utf-8")
    (concepts / "widget/plain.md").write_text(card_without_asset, encoding="utf-8")

    # ASSETS_DIR unset -> exact byte-identical card Markdown
    assert tools.get_card_text(concepts, "widget/bench", assets_dir=None) == card_with_asset
    assert tools.get_card_text(concepts, "widget/bench", assets_dir="") == card_with_asset
    # ASSETS_DIR set, card has no assets -> exact byte-identical card Markdown
    assert tools.get_card_text(concepts, "widget/plain", assets_dir=assets_dir) == card_without_asset

    # ASSETS_DIR set, card has available asset -> plain-text notice appended
    with_notice = tools.get_card_text(concepts, "widget/bench", assets_dir=assets_dir)
    assert with_notice == (
        card_with_asset
        + "\nAvailable visual assets (call get_asset to inspect):\n- shared/bench.png\n"
    )


def test_get_card_notice_omits_held_back_out_of_scope_missing_and_invalid_assets(tmp_path):
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    assets_dir = tmp_path / "assets"

    _write(assets_dir / "shared/visible.png", PNG_A)
    _write(assets_dir / "shared/secret.png", PNG_B)
    _write(assets_dir / "shared/not-an-image.png", b"<svg></svg>")
    _write(assets_dir / "clients/alpha/plan.png", PNG_A)
    _write(assets_dir / "clients/beta/private.png", PNG_A)

    sha_b = hashlib.sha256(PNG_B).hexdigest()
    (assets_dir / "held-back.txt").write_text(f"pic-{sha_b[:12]}\n", encoding="utf-8")

    # Shared card tries to reference shared + held-back + svg + missing + client asset
    (concepts / "widget").mkdir(parents=True)
    (concepts / "widget/shared-card.md").write_text(
        "---\n"
        "title: Shared Card\n"
        "description: Test filtering\n"
        "assets:\n"
        "  - shared/visible.png\n"
        "  - shared/secret.png\n"
        "  - shared/not-an-image.png\n"
        "  - shared/missing.png\n"
        "  - clients/alpha/plan.png\n"
        "---\n\nBody.\n",
        encoding="utf-8",
    )
    shared_out = tools.get_card_text(concepts, "widget/shared-card", clients, assets_dir=assets_dir)
    _, shared_notice = shared_out.split("Available visual assets (call get_asset to inspect):\n", 1)
    assert shared_notice == "- shared/visible.png\n"

    # Client alpha card references its own asset, a shared asset, and beta's asset
    (clients / "alpha/memory").mkdir(parents=True)
    (clients / "alpha/memory/site.md").write_text(
        "---\n"
        "title: Alpha Site\n"
        "description: Site floorplan\n"
        "type: memory\n"
        "sources:\n"
        "  - kind: diagram\n"
        "    asset: clients/alpha/plan.png\n"
        "  - kind: diagram\n"
        "    asset: shared/visible.png\n"
        "  - kind: diagram\n"
        "    asset: clients/beta/private.png\n"
        "---\n\nAlpha body.\n",
        encoding="utf-8",
    )
    alpha_out = tools.get_card_text(
        concepts, "clients/alpha/memory/site", clients, assets_dir=assets_dir
    )
    _, alpha_notice = alpha_out.split("Available visual assets (call get_asset to inspect):\n", 1)
    assert alpha_notice == "- clients/alpha/plan.png\n- shared/visible.png\n"

    # Corrupt held-back.txt fails closed: get_card omits all asset notices
    (assets_dir / "held-back.txt").write_bytes(b"\xff\xfe\n")
    corrupt_out = tools.get_card_text(
        concepts, "widget/shared-card", clients, assets_dir=assets_dir
    )
    assert "Available visual assets" not in corrupt_out
    assert "Body." in corrupt_out


# --------------------------------------------------------------------------
# Tier 2 end-to-end real MCP protocol tests (`get_asset` + resource template)
# --------------------------------------------------------------------------

def test_mcp_two_tier_flow_over_real_stdio_session(tmp_path):
    """End-to-end over a real MCP ClientSession (stdio):
    - Tier 1 (`find_concepts`, `get_card`, `resolve`) emit strictly TextContent (no ImageContent).
    - `get_card` appends a plain-text visual asset notice omitting held-back assets.
    - Tier 2 (`get_asset`) emits genuine `[TextContent, ImageContent]` (NOT JSON-stringified).
    - No MCP resource or resource template offers a second read path.
    """
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    assets_dir = tmp_path / "assets"

    (concepts / "widget").mkdir(parents=True)
    (concepts / "widget/bench.md").write_text(
        "---\n"
        "title: Bench Diagram\n"
        "description: Calibration bench layout diagram\n"
        "product: widget\n"
        "assets:\n"
        "  - shared/diagrams/bench.png\n"
        "  - shared/diagrams/held.png\n"
        "---\n\nBench calibration notes.\n",
        encoding="utf-8",
    )
    (clients / "alpha/memory").mkdir(parents=True)
    (clients / "alpha/memory/floor.md").write_text(
        "---\n"
        "title: Alpha Floor\n"
        "description: Alpha floor layout\n"
        "type: memory\n"
        "status: approved\n"
        "sources:\n"
        "  - kind: diagram\n"
        "    asset: clients/alpha/floor.webp\n"
        "---\n\nAlpha floor notes.\n",
        encoding="utf-8",
    )

    _write(assets_dir / "shared/diagrams/bench.png", PNG_A)
    _write(assets_dir / "shared/diagrams/held.png", PNG_B)
    _write(assets_dir / "clients/alpha/floor.webp", WEBP_BYTES)
    sha_b = hashlib.sha256(PNG_B).hexdigest()
    (assets_dir / "held-back.txt").write_text(f"pic-{sha_b[:12]}\n", encoding="utf-8")

    env = {
        **get_default_environment(),
        "TOOL_PROFILE": "retrieval",
        "CONCEPTS_DIR": str(concepts),
        "CLIENTS_DIR": str(clients),
        "ASSETS_DIR": str(assets_dir),
    }

    async def session_fn(session: ClientSession):
        # Tier 1: find_concepts, get_card, resolve are strictly text-only
        find_res = await session.call_tool("find_concepts", {"query": "bench layout"})
        card_res = await session.call_tool("get_card", {"card_id": "widget/bench"})
        resolve_res = await session.call_tool("resolve", {"ids": ["widget/bench"]})
        client_card_res = await session.call_tool(
            "get_card", {"card_id": "clients/alpha/memory/floor"}
        )

        # Tier 2: get_asset on shared and client assets
        shared_asset_res = await session.call_tool(
            "get_asset", {"asset_id": "shared/diagrams/bench.png"}
        )
        client_asset_res = await session.call_tool(
            "get_asset", {"asset_id": "clients/alpha/floor.webp", "client": "alpha"}
        )
        # Refusals
        held_refusal = await session.call_tool(
            "get_asset", {"asset_id": "shared/diagrams/held.png"}
        )
        scope_refusal = await session.call_tool(
            "get_asset", {"asset_id": "clients/alpha/floor.webp", "client": "beta"}
        )
        unscoped_refusal = await session.call_tool(
            "get_asset", {"asset_id": "clients/alpha/floor.webp"}
        )

        templates = (await session.list_resource_templates()).resource_templates
        resources = (await session.list_resources()).resources

        return (
            find_res, card_res, resolve_res, client_card_res,
            shared_asset_res, client_asset_res,
            held_refusal, scope_refusal, unscoped_refusal,
            templates, resources,
        )

    (
        find_res, card_res, resolve_res, client_card_res,
        shared_asset_res, client_asset_res,
        held_refusal, scope_refusal, unscoped_refusal,
        templates, resources,
    ) = _over_stdio(tmp_path, env, session_fn)

    # Tier 1 must never emit ImageContent
    for res in (find_res, card_res, resolve_res, client_card_res):
        assert not res.is_error
        assert all(isinstance(block, TextContent) for block in res.content)
        assert not any(isinstance(block, ImageContent) for block in res.content)

    # Tier 1 notice lists available asset and omits held-back asset
    card_text = card_res.content[0].text
    _, notice = card_text.split("Available visual assets (call get_asset to inspect):\n", 1)
    assert notice == "- shared/diagrams/bench.png\n"
    _, client_notice = client_card_res.content[0].text.split(
        "Available visual assets (call get_asset to inspect):\n", 1
    )
    assert client_notice == "- clients/alpha/floor.webp\n"

    # Tier 2 get_asset emits genuine TextContent + ImageContent (NOT JSON-stringified list)
    assert not shared_asset_res.is_error
    assert shared_asset_res.structured_content is None
    assert len(shared_asset_res.content) == 2
    assert isinstance(shared_asset_res.content[0], TextContent)
    assert isinstance(shared_asset_res.content[1], ImageContent)
    meta = json.loads(shared_asset_res.content[0].text)
    assert meta == {
        "asset_id": "shared/diagrams/bench.png",
        "mime_type": "image/png",
        "size_bytes": len(PNG_A),
        "sha256": hashlib.sha256(PNG_A).hexdigest(),
    }
    assert shared_asset_res.content[1].mime_type == "image/png"
    assert base64.b64decode(shared_asset_res.content[1].data) == PNG_A

    # Client-scoped get_asset succeeds with matching client
    assert not client_asset_res.is_error
    assert len(client_asset_res.content) == 2
    assert isinstance(client_asset_res.content[1], ImageContent)
    client_meta = json.loads(client_asset_res.content[0].text)
    assert client_meta["client"] == "alpha"
    assert client_meta["mime_type"] == "image/webp"
    assert client_asset_res.content[1].mime_type == "image/webp"
    assert base64.b64decode(client_asset_res.content[1].data) == WEBP_BYTES

    # Refusals
    assert held_refusal.is_error and "held back" in held_refusal.content[0].text
    assert scope_refusal.is_error and "scoped to client" in scope_refusal.content[0].text
    assert unscoped_refusal.is_error and "scoped to client" in unscoped_refusal.content[0].text

    assert templates == [] and resources == []


def test_get_card_returns_the_text_when_the_asset_notice_cannot_be_computed(tmp_path):
    concepts = tmp_path / "concepts"
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    (concepts / "widget").mkdir(parents=True)
    cards = {
        # Not valid YAML: an unquoted colon.
        "widget/colon": "---\ntitle: Waves: the basics\n---\n\nColon body.\n",
        # Valid YAML syntax, but the loader rejects the date with a plain ValueError.
        "widget/date": "---\nsince: 2026-13-45\n---\n\nDate body.\n",
        # Parses, but the asset reference is not an encodable file name.
        "widget/surrogate": '---\nassets:\n  - "shared/\\ud800.png"\n---\n\nSurrogate body.\n',
    }
    for card_id, text in cards.items():
        (concepts / f"{card_id}.md").write_text(text, encoding="utf-8")
    env = {
        **get_default_environment(),
        "TOOL_PROFILE": "retrieval",
        "CONCEPTS_DIR": str(concepts),
        "ASSETS_DIR": str(assets_dir),
    }

    async def session_fn(session: ClientSession):
        return {cid: await session.call_tool("get_card", {"card_id": cid}) for cid in cards}

    for card_id, res in _over_stdio(tmp_path, env, session_fn).items():
        assert not res.is_error, (card_id, res.content[0].text)
        assert res.content[0].text == cards[card_id]


def test_mcp_get_asset_refuses_when_assets_dir_unset(tmp_path):
    concepts = tmp_path / "concepts"
    concepts.mkdir()
    env = {
        **get_default_environment(),
        "TOOL_PROFILE": "retrieval",
        "CONCEPTS_DIR": str(concepts),
    }

    async def session_fn(session: ClientSession):
        return await session.call_tool("get_asset", {"asset_id": "shared/diagrams/bench.png"})

    tool_res = _over_stdio(tmp_path, env, session_fn)
    assert tool_res.is_error and "ASSETS_DIR" in tool_res.content[0].text


def test_get_asset_increments_prometheus_metrics_on_ok_and_error(tmp_path):
    concepts = tmp_path / "concepts"
    assets_dir = tmp_path / "assets"
    concepts.mkdir()
    _write(assets_dir / "shared/ok.png", PNG_A)
    mcp = build_mcp(
        Settings(_env_file=None, tool_profile="retrieval",
                 concepts_dir=str(concepts), assets_dir=str(assets_dir)),
        None,
    )

    ok_labels = {"tool": "get_asset", "outcome": "ok"}
    err_labels = {"tool": "get_asset", "outcome": "error"}
    before_ok = metrics.REGISTRY.get_sample_value("mcp_tool_calls_total", ok_labels) or 0.0
    before_err = metrics.REGISTRY.get_sample_value("mcp_tool_calls_total", err_labels) or 0.0

    result = anyio.run(lambda: mcp.call_tool("get_asset", {"asset_id": "shared/ok.png"}))
    assert len(result.content) == 2
    assert isinstance(result.content[0], TextContent) and isinstance(result.content[1], ImageContent)
    assert (metrics.REGISTRY.get_sample_value("mcp_tool_calls_total", ok_labels) or 0.0) == before_ok + 1

    with pytest.raises(ToolError, match="not found"):
        anyio.run(lambda: mcp.call_tool("get_asset", {"asset_id": "shared/missing.png"}))
    assert (metrics.REGISTRY.get_sample_value("mcp_tool_calls_total", err_labels) or 0.0) == before_err + 1
