"""The ingestion facet pass wired as a console command: it stamps closed-taxonomy facets on
concept cards, idempotently, and is OFF unless BOTH a key and a taxonomy path are configured."""
from __future__ import annotations

from hive.gen.config import FacetPassSettings
from hive.gen.facet_taxonomy import FacetDimension
from hive.gen.facets import read_facets
from hive.gen.scripts.facet_pass import main, process
from hive.gen.systemone import model_has_calibration_posture, parse_declared_models

TAX = [FacetDimension("topic", {"rate-control": "throttling", "allocation": "assigning"})]


class FakeSystemOne:
    """Returns one scripted Choice for the `topic` dimension and records each call."""

    def __init__(self, choice, confidence=0.9):
        self._choice = choice
        self._confidence = confidence
        self.calls: list = []

    def ask(self, state, questions, *, model):
        self.calls.append(state)
        return {"answers": {"topic": {"type": "choice", "choice": self._choice,
                "probabilities": {key: float(key == self._choice)
                                  for key in questions["topic"]["criteria"]},
                "confidence": self._confidence}}}


def _write(root, rel, frontmatter):
    p = root / f"{rel}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\n" + frontmatter + "---\n\nbody\n")
    return p


# --- the gate --------------------------------------------------------------------------

def test_enabled_requires_both_a_key_and_a_taxonomy():
    assert FacetPassSettings(typesafe_api_key="k", facet_taxonomy_path="t").enabled is True
    assert FacetPassSettings(typesafe_api_key="", facet_taxonomy_path="t").enabled is False
    assert FacetPassSettings(typesafe_api_key="k", facet_taxonomy_path="").enabled is False


def test_main_is_a_noop_when_off(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TYPESAFE_API_KEY", "")
    monkeypatch.setenv("FACET_TAXONOMY_PATH", "")
    card = _write(tmp_path, "widgets/throttle", "title: Throttle\ndescription: d\n")
    before = card.read_text()
    assert main([str(tmp_path)]) == 0
    assert "OFF" in capsys.readouterr().out
    assert card.read_text() == before            # nothing changed with the pass off


def test_main_is_a_noop_for_a_model_without_a_calibration_posture(tmp_path, monkeypatch, capsys):
    """A keyed, taxonomy-enabled pass with a non-default model that was never declared
    calibrated must not stamp anything: barriers to facets for a model whose thresholds are
    unproven, clearly and without a trace."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("FACET_TAXONOMY_PATH", "tax.yml")
    monkeypatch.setenv("SYSTEMONE_MODEL", "acme-typer-3")
    monkeypatch.delenv("SYSTEMONE_CALIBRATED_MODELS", raising=False)
    card = _write(tmp_path, "widgets/throttle", "title: Throttle\ndescription: d\n")
    before = card.read_text()
    assert main([str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "OFF" in out and "acme-typer-3" in out and "calibration posture" in out
    assert card.read_text() == before            # nothing changed without a posture


def test_declared_model_entries_are_trimmed_like_the_serve_side(tmp_path, monkeypatch):
    """Focused compatibility coverage: a whitespace-padded SYSTEMONE_CALIBRATED_MODELS entry
    declares the same id hive-serve's trimming accepts, so the pass's posture gate (the same
    decision main() makes before stamping anything) sees a declared model rather than a
    whitespace-y stranger. This is the gate's input parsing; and only the OFF branch of main
    (which needs no network) is exercised here."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("FACET_TAXONOMY_PATH", "tax.yml")
    monkeypatch.setenv("SYSTEMONE_MODEL", "acme-typer-3")
    monkeypatch.setenv("SYSTEMONE_CALIBRATED_MODELS", " acme-typer-3 ,")
    settings = FacetPassSettings()
    assert model_has_calibration_posture(
        settings.systemone_model,
        parse_declared_models(settings.systemone_calibrated_models)) is True
    # And the identical spelling without trimming would mistakenly refuse - the point of the fix.
    assert model_has_calibration_posture(
        settings.systemone_model, {settings.systemone_calibrated_models}) is False


# --- the stamping work -----------------------------------------------------------------

def test_process_stamps_facets_on_a_concept_card(tmp_path):
    card = _write(tmp_path, "widgets/throttle", "title: Throttle\ndescription: how throttling works\n")
    stamped, scanned = process(tmp_path, TAX, FakeSystemOne("rate-control"),
                               model="m", confidence_floor=0.6)
    assert (stamped, scanned) == (1, 1)
    assert read_facets(card.read_text()).get("facets") == {"topic": "rate-control"}


def test_process_is_idempotent_and_makes_no_second_call(tmp_path):
    _write(tmp_path, "widgets/throttle", "title: Throttle\ndescription: how throttling works\n")
    fake = FakeSystemOne("rate-control")
    process(tmp_path, TAX, fake, model="m", confidence_floor=0.6)
    after_first = len(fake.calls)
    stamped, _ = process(tmp_path, TAX, fake, model="m", confidence_floor=0.6)
    assert stamped == 0                          # already stamped -> nothing rewritten
    assert len(fake.calls) == after_first        # and the stamped card is not re-classified


def test_process_skips_index_db_and_non_concept_cards(tmp_path):
    _write(tmp_path, "index", "title: I\ndescription: d\n")                          # by file name
    _write(tmp_path, "widgets/db/table", "title: T\ndescription: d\n")              # on-demand tier
    _write(tmp_path, "widgets/fix", "title: C\ndescription: d\ntype: correction\n")  # non-concept
    concept = _write(tmp_path, "widgets/throttle",
                     "title: Throttle\ndescription: how throttling works\n")
    fake = FakeSystemOne("rate-control")
    stamped, scanned = process(tmp_path, TAX, fake, model="m", confidence_floor=0.6)
    assert (stamped, scanned) == (1, 1)          # only the one real concept card
    assert "facets" in read_facets(concept.read_text())
    assert len(fake.calls) == 1                  # skipped cards were never classified


def test_process_leaves_a_card_unlabelled_when_the_choice_is_none(tmp_path):
    card = _write(tmp_path, "widgets/vague", "title: Vague\ndescription: nothing specific\n")
    stamped, scanned = process(tmp_path, TAX, FakeSystemOne("none", 0.9),
                               model="m", confidence_floor=0.6)
    assert (stamped, scanned) == (0, 1)          # scanned, but no confident real label -> not stamped
    assert "facets" not in read_facets(card.read_text())
