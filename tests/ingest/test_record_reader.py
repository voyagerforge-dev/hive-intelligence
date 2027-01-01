"""The records that a job writes are read by `hive.gen.records`, which backs `get_record` of
hive-serve and the citation lint. Every id that the writer gives out must resolve there."""
import json
import shutil
from pathlib import Path

import pytest
import yaml

from hive.gen.records import Library, parse_id, record_roots
from hive.gen.scripts import citation_lint
from hive.ingest.diagram.extract import extract_diagrams
from hive.ingest.docling import DoclingReader, DoclingServe, LocalDocling
from hive.ingest.document.extract import extract_documents
from hive.ingest.jobs import JobStore
from hive.ingest.scan import scan_folder
from tests.ingest import builders as b
from tests.ingest import visiobuild as v
from tests.ingest.fake_docling import FakeServe, serving

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(params=["widgets", "tracked"])
def corpus(request, tmp_path):
    """The document records of a job, copied into the folder of a client."""
    folder = tmp_path / "folder"
    b.write(folder / "Widget Design v1.2.docx", (FIXTURES / f"{request.param}.docx").read_bytes())
    document = json.loads((FIXTURES / f"{request.param}.docling.json").read_text(encoding="utf-8"))
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(folder, store)["job"]
    with serving(FakeServe(document, pending_polls=0)) as server:
        reader = DoclingReader(DoclingServe(server.url), LocalDocling(version=lambda: None))
        assert extract_documents(store, job, reader, namespace="acme")["extracted"] == 1
    shutil.copytree(store.directory / job / "documents",
                    tmp_path / "corpus/clients/acme/documents")
    return tmp_path / "corpus"


def written(corpus) -> tuple[Path, list[str]]:
    """(the record folder, every id that the writer gives to something a card can cite)"""
    [header_file] = corpus.glob("clients/acme/documents/*/*/record.yaml")
    header = yaml.safe_load(header_file.read_text(encoding="utf-8"))
    directory = header_file.parent
    ids = [header["cite"]]
    for key in ("sections", "tables", "figures"):
        ids += [item["cite"] for item in header[key]]
    ids += [f"{table['cite']}.r0" for table in header["tables"]]
    with (directory / "rows.jsonl").open(encoding="utf-8") as handle:
        ids += [json.loads(line)["id"] for line in handle]
    with (directory / "ledger.jsonl").open(encoding="utf-8") as handle:
        ids += [e["id"] for e in map(json.loads, handle)
                if e["kind"] == "tracked change" and e["state"] == "recorded"]
    return directory, ids


def test_every_citable_id_of_a_written_record_resolves(corpus):
    _, ids = written(corpus)
    library = Library(record_roots("", corpus / "clients", "acme"))
    for each in ids:
        version, element = library.resolve(parse_id(each))
        assert library.change(parse_id(each)) is None
        if element.type == "section":
            heading = f"{{#{element.anchor}}}"
            assert heading in version.section_text(str(element.anchor)).split("\n")[0]
    assert any("#t1.r1" in each for each in ids)


def test_the_citation_lint_passes_on_a_card_that_cites_them(corpus, capsys):
    _, ids = written(corpus)
    card = corpus / "clients/acme/memory/widgets.md"
    card.parent.mkdir(parents=True)
    front = yaml.safe_dump({"type": "memory", "sources": [{"kind": "record", "ref": i}
                                                          for i in ids]})
    card.write_text(f"---\n{front}---\nBody.\n", encoding="utf-8")
    (corpus / "concepts").mkdir()
    code = citation_lint.main([str(corpus / "concepts"), "--clients", str(corpus / "clients")])
    out = capsys.readouterr().out
    assert code == 0, out
    assert f"{len(ids)} record citations in 1 cards: 0 errors" in out


def test_every_node_and_edge_of_a_written_diagram_record_resolves(tmp_path):
    shapes = (v.shape(1, v.at(1, 5), "Receive widget") + v.shape(2, v.at(4, 5), "Check widget")
              + v.shape(4, v.line((1.5, 5), (3.5, 5)), "ok"))
    connects = v.glue(4, "Begin", 1) + v.glue(4, "End", 2)
    v.vsdx(tmp_path / "folder" / "Widget Flow v2.vsdx", [v.page(shapes, connects)])
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(tmp_path / "folder", store)["job"]
    assert extract_diagrams(store, job, namespace="acme")["failed"]["count"] == 0
    shutil.copytree(store.directory / job / "diagrams" / "records",
                    tmp_path / "corpus/clients/acme/diagrams")

    [file] = (tmp_path / "corpus/clients/acme/diagrams").glob("*.yaml")
    record = yaml.safe_load(file.read_text(encoding="utf-8"))
    assert record["cite"] == "acme/diagram/widget-flow@v2"
    library = Library(record_roots("", tmp_path / "corpus/clients", "acme"))
    [edge] = record["edges"]
    for anchor in (None, edge["id"], *(node["id"] for node in record["nodes"])):
        record_id = parse_id(record["cite"] + (f"#{anchor}" if anchor else ""))
        library.resolve(record_id)
        assert library.change(record_id) is None
    _, found = library.resolve(parse_id(f"{record['cite']}#{edge['id']}"))
    assert (found.data["from_label"], found.data["to_label"]) == ("Receive widget",
                                                                  "Check widget")
