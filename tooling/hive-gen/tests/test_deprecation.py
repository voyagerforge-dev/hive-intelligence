"""hive-gen's model stages are deprecated, and every way into one has to say so. Facet stamp,
conformance, index and the rest of the package are not deprecated and must stay quiet.

Source of the intent: the deprecation recorded in docs/reference/hive-gen.md.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import tomllib
import warnings
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from hivegen.assign import assign_docs, classify_doc
from hivegen.card import build_okf_card, distill_concept
from hivegen.classify_facets import stamp_card
from hivegen.classify_regime import classify_card_regime
from hivegen.facet_taxonomy import FacetDimension
from hivegen.load import Doc, load_docs_local
from hivegen.promote import promote
from hivegen.retopic import classify as retopic_classify
from hivegen.run import generate_drafts
from hivegen.taxonomy import Concept, load_taxonomy, propose_taxonomy, write_taxonomy

PACKAGE_ROOT = Path(__file__).resolve().parents[1]

NOTICE = (
    "hive-gen's model stages (taxonomy, assignment and distillation) are deprecated and will "
    "be removed in a later release. Ingest with hive-ingest on the assistant route, and "
    "publish through the Hive App connector."
)

CONCEPT = Concept(id="wave-template", title="Wave Template")
DOC = Doc("wave-template.md", "wave-template.md", "Wave template body.")


def _reply(system: str) -> str:
    if "FINE-GRAINED taxonomy" in system:
        return json.dumps({"concepts": [CONCEPT.model_dump()]})
    if "classify a reference document" in system:
        return json.dumps({"concept_id": CONCEPT.id})
    return json.dumps({"title": "Wave Template", "description": "d", "tags": ["w"],
                       "related": [], "body": "Prose."})


class FakeLLM:
    def complete(self, system, user):
        return _reply(system)


class _Gateway(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        reply = _reply(body["messages"][0]["content"])
        payload = json.dumps({"choices": [{"message": {"content": reply}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


@contextmanager
def _gateway():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Gateway)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()


def _env(**extra: str) -> dict[str, str]:
    """The operator's environment: Python's default warning filters, and no proxy in front
    of the stand-in gateway."""
    drop = ("PYTHONWARNINGS", "http_proxy", "https_proxy", "all_proxy")
    env = {k: v for k, v in os.environ.items() if k.lower() not in {d.lower() for d in drop}}
    return {**env, **extra}


def _python(*args: str, cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, *args], cwd=cwd, env=_env(**env),
                          capture_output=True, text=True, timeout=60, check=False)


# --------------------------------------------------------------------------
# Deprecated: every way into a model stage warns, and still does its job.
# --------------------------------------------------------------------------

def test_both_gates_of_the_pipeline_runner_still_work_and_warn_once_each(tmp_path):
    # `python -m hivegen.run` under Python's default warning filters: an in-process
    # `pytest.warns` would also pass for a warning those filters never print.
    corpus, atomic = tmp_path / "corpus", tmp_path / "atomic"
    corpus.mkdir()
    atomic.mkdir()
    (atomic / DOC.name).write_text(DOC.text)

    with _gateway() as base:
        env = {"CARD_CORPUS_ROOT": str(corpus), "ATOMIC_SOURCE": "local",
               "ATOMIC_DIR": str(atomic), "SLICE_AREA": "", "CORPUS_PROFILE": "",
               "BIFROST_BASE": base, "BIFROST_API_KEY": "k", "BIFROST_TEMPERATURE": ""}
        gate1 = _python("-m", "hivegen.run", cwd=tmp_path, **env)
        assert gate1.returncode == 0, gate1.stderr
        (corpus / "taxonomy.draft.yaml").rename(corpus / "taxonomy.yaml")
        gate2 = _python("-m", "hivegen.run", cwd=tmp_path, **env)
        assert gate2.returncode == 0, gate2.stderr

    assert "GATE 1" in gate1.stdout and "GATE 2" in gate2.stdout
    assert (corpus / "drafts" / "wave-template.md").is_file()
    for run in (gate1, gate2):
        assert f"DeprecationWarning: {NOTICE}" in run.stderr
        assert run.stderr.count("DeprecationWarning") == 1, run.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_the_detached_pipeline_script_prints_the_notice_to_the_terminal(tmp_path):
    # The run it starts is detached and logs to a file, so a warning from Python alone never
    # reaches the person who typed the command. A copy of the script in a scratch tree, with
    # stand-ins for `setsid` and `uv`, so nothing is really detached or written here.
    scripts = tmp_path / "tooling" / "hive-gen" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(PACKAGE_ROOT / "scripts" / "run_pipeline.sh", scripts)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("setsid", "uv"):
        (bin_dir / name).write_text("#!/bin/sh\nexit 0\n")
        (bin_dir / name).chmod(0o755)

    run = subprocess.run(["bash", str(scripts / "run_pipeline.sh")],
                         env=_env(PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}"),
                         capture_output=True, text=True, timeout=60, check=False)

    assert run.returncode == 0, run.stderr
    assert "pipeline detached" in run.stdout
    assert f"DeprecationWarning: {NOTICE}" in run.stderr


MODEL_STAGES = {
    "propose_taxonomy": lambda tmp: propose_taxonomy([DOC], FakeLLM()),
    "classify_doc": lambda tmp: classify_doc(DOC, [CONCEPT], FakeLLM()),
    "assign_docs": lambda tmp: assign_docs([DOC], [CONCEPT], FakeLLM()),
    "distill_concept": lambda tmp: distill_concept(CONCEPT, [DOC], FakeLLM(), max_chars=1000,
                                                   today="2026-06-29"),
    "generate_drafts": lambda tmp: generate_drafts([DOC], [CONCEPT], FakeLLM(), FakeLLM(),
                                                   drafts_dir=tmp, max_chars=1000,
                                                   today="2026-06-29"),
}


@pytest.mark.parametrize("stage", MODEL_STAGES)
def test_each_model_stage_warns_its_caller_once_and_still_returns_a_result(stage, tmp_path):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = MODEL_STAGES[stage](tmp_path)

    assert result
    assert [(w.category, str(w.message), w.filename) for w in caught] == [
        (DeprecationWarning, NOTICE, __file__)]


def test_a_stage_that_fails_does_not_silence_the_next_one():
    class Broken:
        def complete(self, system, user):
            raise RuntimeError("gateway down")

    with pytest.warns(DeprecationWarning), pytest.raises(RuntimeError):
        assign_docs([DOC], [CONCEPT], Broken())
    with pytest.warns(DeprecationWarning, match="model stages"):
        assign_docs([DOC], [CONCEPT], FakeLLM())


# --------------------------------------------------------------------------
# Kept: nothing here says it is deprecated.
# --------------------------------------------------------------------------

def _console_modules() -> list[str]:
    with (PACKAGE_ROOT / "pyproject.toml").open("rb") as fh:
        return [target.split(":")[0] for target in tomllib.load(fh)["project"]["scripts"].values()]


def _assert_quiet(run: subprocess.CompletedProcess[str]) -> None:
    assert run.returncode == 0, run.stderr
    assert "model stages" not in run.stdout + run.stderr, run.stderr


@pytest.mark.parametrize("module", _console_modules())
def test_no_installed_command_warns(module, tmp_path):
    _assert_quiet(_python("-W", "always::DeprecationWarning", "-m", module, "--help", cwd=tmp_path))


def test_facet_stamp_conformance_and_index_still_run_without_a_warning(tmp_path):
    atomic, concepts = tmp_path / "atomic", tmp_path / "concepts"
    atomic.mkdir()
    (concepts / "widget").mkdir(parents=True)
    (atomic / DOC.name).write_text('---\nversion: "2020"\n---\nbody\n')
    card = concepts / "widget" / "wave-template.md"
    card.write_text(build_okf_card(
        {"type": "concept", "title": "Wave Template", "description": "d", "tags": [],
         "resource": "", "sources": [{"kind": "source-doc", "ref": DOC.name}], "related": [],
         "distilled_at": "2026-06-29", "status": "approved"}, "Prose."))
    quiet = ("-W", "always::DeprecationWarning")

    _assert_quiet(_python(*quiet, str(PACKAGE_ROOT / "scripts" / "product_facet_apply.py"),
                          str(concepts), str(atomic), "widget", "demo", cwd=tmp_path))
    _assert_quiet(_python(*quiet, "-m", "hivegen.scripts.facet_pass", str(concepts), cwd=tmp_path,
                          TYPESAFE_API_KEY="", FACET_TAXONOMY_PATH=""))
    _assert_quiet(_python(*quiet, "-m", "hivegen.scripts.conformance_pass", str(concepts),
                          cwd=tmp_path))
    _assert_quiet(_python(*quiet, "-m", "hivegen.scripts.index_generate", str(concepts),
                          cwd=tmp_path))

    stamped = yaml.safe_load(card.read_text().split("---")[1])
    assert stamped["product"] == "widget" and stamped["resource"]
    assert (concepts / "index.md").is_file()


def test_the_library_around_the_model_stages_does_not_warn(tmp_path):
    class SystemOne:
        def ask(self, state, questions, *, model):
            return {"answers": {}}

    class Labels:
        def complete(self, system, user):
            return '{"label": "none", "topic": "waves", "confidence": 1}'

    drafts, concepts = tmp_path / "drafts", tmp_path / "concepts"
    drafts.mkdir()
    concepts.mkdir()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        write_taxonomy(tmp_path / "taxonomy.yaml", [CONCEPT])
        assert load_taxonomy(tmp_path / "taxonomy.yaml") == [CONCEPT]
        assert load_docs_local(tmp_path) == []
        card = build_okf_card({"title": "t"}, "body")
        assert promote(drafts, concepts, "widget") == ([], {})
        assert stamp_card(card, "t", "d", [FacetDimension("kind", {"a": "A"})], SystemOne(),
                          model="jev-1.13.0") == card
        assert classify_card_regime(card, Labels())["label"] == "none"
        assert retopic_classify(card, Labels(), {"waves": "Waves"}) == "waves"

    assert [str(w.message) for w in caught if "model stages" in str(w.message)] == []
