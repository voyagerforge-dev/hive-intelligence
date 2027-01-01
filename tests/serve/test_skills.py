"""Skills over MCP from a corpus's SKILLS_DIR (step 3 of the MCP upgrade plan).

Every test drives the real HTTP app, because what a client sees - the capability, the entry, the
bytes of a read - is the contract, and the digest in an entry is only worth something if the
bytes `resources/read` returns hash to it.
"""
import base64
import hashlib
import json
import os

import pytest
from fastapi.testclient import TestClient

from hive.serve.config import Settings
from hive.serve.server import build_http_app

META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "invented-assistant", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {}}

GUIDE = b"""---
name: kite-guide
description: Answer kite questions from the invented corpus.
license: Apache-2.0
metadata:
  audience: consultants
---

# Kite guide

Read references/ribbons.md before you answer.
"""
RIBBONS = b"# Ribbons\n\nSpare ribbons are in the blue drawer.\n"
# Bytes that are not UTF-8, so the file can only travel as base64.
SWATCH = bytes(range(256))


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def write_skill(root, name, files):
    for relative, data in files.items():
        path = root / name / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


@pytest.fixture
def corpus(tmp_path):
    concepts = tmp_path / "concepts"
    concepts.mkdir()
    (concepts / "kites.md").write_text("---\ntitle: Kites\ndescription: d\n---\n\nbody\n")
    return tmp_path


def serve(corpus, skills_dir):
    settings = Settings(concepts_dir=str(corpus / "concepts"), skills_dir=skills_dir,
                        tool_profile="retrieval")
    return TestClient(build_http_app(settings), base_url="http://localhost:8000")


def call(client, method, params=None):
    """One stateless 2026-07-28 request, with the routing headers that revision requires."""
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28",
               "Mcp-Method": method}
    if method == "resources/read":
        headers["Mcp-Name"] = params["uri"]
    return client.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": (params or {}) | {"_meta": META}})


def legacy_call(client, method, params=None):
    """One request from a 2025-11-25 client, whose answer arrives as a server-sent event."""
    reply = client.post("/mcp", headers={"Accept": "application/json, text/event-stream",
                                         "MCP-Protocol-Version": "2025-11-25"},
                        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    [data] = [line[len("data: "):] for line in reply.text.splitlines() if line.startswith("data: ")]
    return json.loads(data)


def test_skills_dir_is_served_as_skills_whose_reads_match_their_digests(corpus):
    skills = corpus / "skills"
    write_skill(skills, "kite-guide", {"SKILL.md": GUIDE, "references/ribbons.md": RIBBONS,
                                       "assets/swatch.bin": SWATCH, ".DS_Store": b"editor"})
    (skills / "README.md").write_text("Not a skill.\n")
    with serve(corpus, str(skills)) as client:
        discovered = call(client, "server/discover").json()["result"]
        listed = call(client, "skills/list").json()["result"]
        got = call(client, "skills/get", {"uri": "skill://kite-guide/SKILL.md"}).json()["result"]
        reads = {uri: call(client, "resources/read", {"uri": uri}).json()["result"]["contents"][0]
                 for uri in ("skill://kite-guide/SKILL.md", "skill://kite-guide/references/ribbons.md",
                             "skill://kite-guide/assets/swatch.bin")}
        missing = call(client, "skills/get", {"uri": "skill://kite-guide-two/SKILL.md"}).json()
        hidden = call(client, "resources/read", {"uri": "skill://kite-guide/.DS_Store"}).json()

    assert discovered["capabilities"]["extensions"] == {"io.modelcontextprotocol/skills": {"directoryRead": True}}
    assert "resources" in discovered["capabilities"]
    entry = {"uri": "skill://kite-guide/SKILL.md",
             "frontmatter": {"name": "kite-guide",
                             "description": "Answer kite questions from the invented corpus.",
                             "license": "Apache-2.0", "metadata": {"audience": "consultants"}},
             "resources": [
                 {"uri": "skill://kite-guide/SKILL.md", "digest": digest(GUIDE), "size": len(GUIDE)},
                 {"uri": "skill://kite-guide/assets/swatch.bin", "digest": digest(SWATCH),
                  "size": len(SWATCH)},
                 {"uri": "skill://kite-guide/references/ribbons.md", "digest": digest(RIBBONS),
                  "size": len(RIBBONS)}]}
    assert listed["skills"] == [entry]
    assert {"ttlMs", "cacheScope", "resultType"} <= set(listed)
    assert got["skill"] == entry
    assert reads["skill://kite-guide/SKILL.md"]["mimeType"] == "text/markdown"
    assert reads["skill://kite-guide/SKILL.md"]["text"].encode() == GUIDE
    assert reads["skill://kite-guide/references/ribbons.md"]["text"].encode() == RIBBONS
    assert base64.b64decode(reads["skill://kite-guide/assets/swatch.bin"]["blob"]) == SWATCH
    assert missing["error"]["code"] == -32602
    assert hidden["error"]["code"] == -32602


def test_a_client_on_an_older_protocol_gets_entries_without_the_newer_cache_fields(corpus):
    """ttlMs, cacheScope and resultType do not exist before 2026-07-28; a strict older client
    rejects a result carrying keys its schema does not have."""
    skills = corpus / "skills"
    write_skill(skills, "kite-guide", {"SKILL.md": GUIDE})
    with serve(corpus, str(skills)) as client:
        opened = legacy_call(client, "initialize", {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "invented-assistant", "version": "1"}})
        listed = legacy_call(client, "skills/list")["result"]
    assert opened["result"]["protocolVersion"] == "2025-11-25"
    assert set(listed) == {"skills"}
    assert listed["skills"][0]["resources"] == [
        {"uri": "skill://kite-guide/SKILL.md", "digest": digest(GUIDE), "size": len(GUIDE)}]


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_skills_dir_serves_no_skills_rather_than_the_working_directory(
        corpus, monkeypatch, value):
    """Path("") is Path("."): an empty setting must mean off, not the folder the server started in."""
    write_skill(corpus, "kite-guide", {"SKILL.md": GUIDE})
    monkeypatch.chdir(corpus)
    with serve(corpus, value) as client:
        discovered = call(client, "server/discover").json()["result"]
        listed = call(client, "skills/list").json()
    assert "extensions" not in discovered["capabilities"]
    assert listed["error"]["code"] == -32601


def test_a_skills_dir_that_is_missing_or_a_file_refuses_naming_the_setting(corpus):
    (corpus / "skills.txt").write_text("not a folder\n")
    for value in (str(corpus / "absent"), str(corpus / "skills.txt")):
        with pytest.raises(SystemExit, match="SKILLS_DIR"):
            serve(corpus, value)


@pytest.mark.parametrize(("files", "reason"), [
    ({}, "holds no skill folder"),
    ({"README.md": b"# Not a skill\n"}, "holds no skill folder"),
    ({"kite-guide/notes.md": b"# No SKILL.md\n"}, "has no SKILL.md"),
    ({"kite-guide/SKILL.md": GUIDE, "tide-tables/notes.md": b"# No SKILL.md\n"}, "tide-tables has no SKILL.md"),
    ({"kite-guide/SKILL.md": GUIDE.replace(b"name: kite-guide", b"name: kite-help")},
     "name must be 'kite-guide'"),
    ({"Kite_Guide/SKILL.md": GUIDE.replace(b"name: kite-guide", b"name: Kite_Guide")},
     "name must be 1-64 lowercase letters"),
    ({"kite-guide/SKILL.md": b"---\nname: kite-guide\n---\n\nNo description.\n"},
     "description must contain 1 to 1024 characters"),
    ({"kite-guide/SKILL.md": b"---\nname: kite-guide\ndescription: '   '\n---\n\nBlank.\n"},
     "needs a description that is not blank"),
    ({"kite-guide/SKILL.md": b"# No frontmatter\n"}, "must start with YAML frontmatter"),
    ({"kite-guide/SKILL.md": GUIDE.replace(b"license: Apache-2.0", b"license: !!str Apache-2.0")},
     "cannot use YAML aliases or tags"),
])
def test_a_skill_that_fails_a_check_refuses_the_whole_folder(corpus, files, reason):
    skills = corpus / "skills"
    skills.mkdir()
    for relative, data in files.items():
        path = skills / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    with pytest.raises(SystemExit, match="SKILLS_DIR") as refused:
        serve(corpus, str(skills))
    assert reason in str(refused.value)


@pytest.mark.parametrize("link", ["kite-guide/private.md", "private-guide"])
def test_a_symbolic_link_is_refused_so_no_file_outside_skills_dir_is_published(corpus, link):
    skills = corpus / "skills"
    write_skill(skills, "kite-guide", {"SKILL.md": GUIDE})
    (corpus / "private.md").write_text("A file that must not be served.\n")
    write_skill(corpus / "outside", "private-guide", {"SKILL.md": GUIDE.replace(b"kite-guide", b"private-guide")})
    target = corpus / "outside" / "private-guide" if link == "private-guide" else corpus / "private.md"
    (skills / link).symlink_to(target)
    with pytest.raises(SystemExit, match="symbolic link") as refused:
        serve(corpus, str(skills))
    assert "SKILLS_DIR" in str(refused.value)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file whatever its permissions")
@pytest.mark.parametrize("unreadable", ["ribbons", "ribbons/sizes.md"])
def test_an_unreadable_part_of_a_skill_refuses_rather_than_serving_the_skill_without_it(
        corpus, unreadable):
    skills = corpus / "skills"
    write_skill(skills, "kite-guide", {"SKILL.md": GUIDE, "ribbons/sizes.md": RIBBONS})
    locked = skills / "kite-guide" / unreadable
    mode = locked.stat().st_mode
    locked.chmod(0)
    try:
        with pytest.raises(SystemExit, match="cannot be read") as refused:
            serve(corpus, str(skills))
    finally:
        locked.chmod(mode)
    assert "SKILLS_DIR" in str(refused.value) and unreadable in str(refused.value)


def test_a_skill_over_the_extension_limits_refuses_before_its_files_are_read(corpus):
    """512 files and 16 MiB are the most a client must accept. The size is taken from the file
    system, so a sparse file of 16 MiB and one byte is refused without being read."""
    many, large = corpus / "many", corpus / "large"
    write_skill(many, "kite-guide", {"SKILL.md": GUIDE} | {f"notes/{n}.md": b"n\n" for n in range(512)})
    write_skill(large, "kite-guide", {"SKILL.md": GUIDE})
    with open(large / "kite-guide" / "sparse.bin", "wb") as sparse:
        sparse.truncate(16 * 1024 * 1024 + 1 - len(GUIDE))
    with pytest.raises(SystemExit, match="has 513 files; a skill may have at most 512"):
        serve(corpus, str(many))
    with pytest.raises(SystemExit, match="a skill may hold at most 16777216"):
        serve(corpus, str(large))


def test_an_unquoted_date_in_the_frontmatter_is_served_as_the_text_it_reads(corpus):
    """Frontmatter is typed by the YAML 1.2 core schema, as a client verifying the entry types
    it, so a date is the text written in the file and not a value with no JSON form."""
    skills = corpus / "skills"
    write_skill(skills, "kite-guide", {"SKILL.md": GUIDE.replace(b"license:", b"since: 2026-10-09\nlicense:")})
    with serve(corpus, str(skills)) as client:
        listed = call(client, "skills/list").json()["result"]
    assert listed["skills"][0]["frontmatter"]["since"] == "2026-10-09"
