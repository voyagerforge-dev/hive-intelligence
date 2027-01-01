"""A synthetic corpus and a synthetic document record for the gap map and placement tests.
Every name here is invented; no client file is involved."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

from hive.ingest.docling import DoclingReader, DoclingServe, LocalDocling
from hive.ingest.document.extract import extract_documents
from hive.ingest.jobs import JobStore
from hive.ingest.scan import scan_folder
from tests.ingest import builders as b
from tests.ingest.doclingjson import Doc
from tests.ingest.fake_docling import FakeServe, serving

NAME = "Widget Interfaces v1.0.pdf"
DOCUMENT = "acme/doc/widget-interfaces@v1.0"
COLUMNS = ["Reason", "Topic", "Message", "Service", "Mode"]
VENDOR = ["Create Vendor", "VENDORS_IN_Q", "ALL_LoadVendors", "StoreVendorBatch", "None"]
GEAR = ["Create Gear", "GEARS_IN_Q", "ALL_LoadGears", "StoreGearBatch", "None"]
VENDOR_CARD = "clients/acme/memory/m01-vendor-interfaces"
COUNT_CARD = "clients/acme/memory/m02-cycle-count"
SHARED_CARD = "gear/gear-import"


def card(corpus: Path, card_id: str, body: str, **front: object) -> Path:
    """A card by its id, as `hive-serve` names it: `<product>/<slug>` or
    `clients/<client>/memory/<slug>`."""
    relative = card_id if card_id.startswith("clients/") else f"concepts/{card_id}"
    path = corpus / f"{relative}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = {"type": "concept", "title": path.stem.replace("-", " "), "status": "approved",
              **front}
    path.write_text(f"---\n{yaml.safe_dump(fields, sort_keys=False)}---\n\n{body}\n",
                    encoding="utf-8")
    return path


def memory(corpus: Path, card_id: str, body: str, **front: object) -> Path:
    return card(corpus, card_id, body,
                **{"type": "memory", "client": "acme", "product": "gear", **front})


def corpus(root: Path) -> Path:
    memory(root, VENDOR_CARD,
           "Vendor master data goes to the queue `VENDORS_IN_Q`. The import calls "
           "StoreVendorBatch.", title="Vendor interfaces",
           description="How vendor master data reaches the widget system.")
    memory(root, COUNT_CARD, "A cycle count of a widget bin starts from the count screen.",
           title="Cycle count", description="How Acme counts widget stock.")
    card(root, SHARED_CARD,
         "The product imports gears with StoreGearBatch and reads the queue GEARS_IN_Q.",
         title="Gear import", description="How the product imports gears.", product="gear")
    return root


def table_record(store: JobStore, folder: Path, rows: list[list[str]],
                 columns: list[str] = COLUMNS, namespace: str = "acme", name: str = NAME) -> str:
    """A job with one document record that holds one table, `t1`, under the heading
    'Interface configuration'."""
    folder.mkdir(parents=True)
    doc = Doc()
    doc.page(1)
    doc.heading("Interface configuration", page=1)
    doc.table([columns, *rows], page=1)
    content = b.titled_pdf(folder / name, name).read_bytes()
    with serving(FakeServe(lambda data: {content: doc.json()}[data], pending_polls=0)) as server:
        reader = DoclingReader(DoclingServe(server.url), LocalDocling(version=lambda: None))
        job = scan_folder(folder, store)["job"]
        summary = extract_documents(store, job, reader, namespace=namespace)
    assert summary["failed"]["count"] == 0, summary["failed"]
    return job


def row(number: int) -> str:
    return f"{DOCUMENT}#t1.r{number}"


def placements(store: JobStore, job: str) -> dict[str, dict]:
    """{element: its line of the placement ledger of a job}"""
    lines = (store.directory / job / "placements.jsonl").read_text(encoding="utf-8").splitlines()
    return {entry["element"]: entry for entry in map(json.loads, lines)}


def snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file()}
