"""Records that are too large are split, and nothing of them is lost or changed."""
import json

import pytest

from hive.apispec import parts
from hive.apispec.run import RunError, build, check

from . import builders as b


def large() -> dict:
    spec = b.openapi()
    for number in range(150):
        spec["paths"][f"/things/{number}"] = {"get": {
            "tags": ["Things"], "operationId": f"thing{number}",
            "description": f"Thing {number}. " + "Words about it. " * 30,
            "responses": {"200": {"description": "ok"}}}}
    spec["components"]["schemas"]["Wide"] = {
        "type": "object",
        "description": "[not a link](/card/widgets/api/db/nothing)",
        "properties": {f"field_{n}": {"type": "string", "description": "d" * 80}
                       for n in range(600)},
    }
    # one line longer than a whole record
    spec["components"]["schemas"]["Long"] = {"type": "string", "default": "x|" * 50_000}
    return spec


@pytest.fixture
def built(tmp_path):
    b.write(tmp_path / "specs" / "widgets.json", large())
    out = tmp_path / "out"
    build(tmp_path / "specs", out, "widgets")
    return tmp_path / "specs", out


def test_large_records_are_split_below_the_limit_and_pass_the_check(built):
    source, out = built
    rows = [json.loads(line) for line in (out / "db" / "manifest.jsonl").read_text().splitlines()]
    split = {r["id"].rsplit("/", 1)[-1]: r["parts"] for r in rows
             if r.get("parts") and r["kind"] != "endpoint"}
    assert {"Things", "Wide", "Long"} <= set(split) and min(split.values()) > 1
    assert all(p.stat().st_size <= parts.HARD_LIMIT for p in (out / "db").rglob("*.md"))
    endpoints = [r for r in rows if r["kind"] == "endpoint" and r["module_id"].endswith("/Things")]
    assert len(endpoints) == 150
    assert len({r["id"] for r in endpoints}) > 1  # each names the part that holds it
    assert check(source, out).counts["operations"] == len(
        [r for r in rows if r["kind"] == "endpoint"])


def rows_of(out):
    return [json.loads(line) for line in (out / "db" / "manifest.jsonl").read_text().splitlines()]


def test_a_record_of_very_many_parts_keeps_its_list_of_parts_below_the_limit(tmp_path):
    spec, tag = b.openapi(), "T" * 110
    for number in range(1200):
        spec["paths"][f"/things/{'x' * 90}/{number}"] = {"get": {
            "tags": [tag], "operationId": f"thing{number}",
            "description": "Words about it. " * 300, "responses": {"200": {"description": "ok"}}}}
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "widgets.json", spec)
    build(source, out, "widgets")
    assert all(p.stat().st_size <= parts.HARD_LIMIT for p in (out / "db").rglob("*.md"))
    parent = next((out / "db" / "modules").rglob(f"{tag}.md"))
    count = len(list(parent.parent.glob(f"{tag}~part-*.md")))
    covered = []
    for line in parent.read_text().split("## Parts", 1)[1].splitlines():
        if line[:3].startswith("| ") and line[2].isdigit():
            first, _, last = line.split("|")[1].strip().partition("-")
            covered += range(int(first), int(last or first) + 1)
    assert covered == list(range(1, count + 1))
    assert check(source, out).counts["operations"] == 1203


def test_a_schema_that_very_many_files_share_names_them_all_in_small_records(tmp_path):
    source, out = tmp_path / "specs", tmp_path / "out"
    names = [f"service-number-{n:05d}.json" for n in range(1500)]
    for name in names:
        b.write(source / name, {"openapi": "3.1.0", "components": {"schemas": {
            "Error": {"type": "object", "properties": {"code": {"type": "string"}}}}}})
    build(source, out, "widgets")
    assert all(p.stat().st_size <= parts.HARD_LIMIT for p in (out / "db").rglob("*.md"))
    shared = [r for r in rows_of(out) if r["kind"] == "schema" and not r.get("part_of")]
    assert len(shared) == 1 and len(shared[0]["groups"]) == 1500
    held = "".join(p.read_text() for p in (out / "db" / "schemas" / "shared").glob("*.md"))
    assert all(f"- {name}\n" in held for name in names)
    assert check(source, out).counts["schemas"] == 1500


def test_check_finds_a_changed_part(built):
    source, out = built
    path = next((out / "db" / "modules").rglob("Things~part-002.md"))
    text = path.read_text()
    assert '"description": "ok"' in text
    path.write_text(text.replace('"description": "ok"', '"description": "no"', 1))
    with pytest.raises(RunError, match="no such operation with this source"):
        check(source, out)


@pytest.mark.parametrize("budget", [400, 1000, 5000])
def test_split_and_join_give_the_same_body(budget):
    table = ["| A | B |", "|---|---|", *[f"| {n} | {'v' * (n % 50)} |" for n in range(200)]]
    body = "\n".join([
        "# Title", "", *table, "", "## Section", "", "```json", *["  \"k\": 1,"] * 100,
        "y" * 3000, "```", "", '<a id="one"></a>', "### GET /one", "é" * 2500, "",
    ])
    regions = parts.split_body(body, budget)
    assert parts.join_parts(regions) == body
