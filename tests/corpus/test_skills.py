"""`hive corpus skills` writes each of the four skills from one template. Intent: what a corpus
relies on is a setting, and a switched-off behaviour is not in its skills.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from hive.corpus import skills
from hive.serve.skills import load_skills
from tests.corpus.builders import write

REPOSITORY = Path(__file__).resolve().parents[2]


def built(tmp_path: Path, **settings: object) -> dict[str, str]:
    write(tmp_path, "corpus/corpus-skills.yaml",
          yaml.safe_dump({"product": "Widget Manager", **settings}))
    assert skills.main(["--root", str(tmp_path / "corpus"), "--out", str(tmp_path / "out")]) == 0
    return {name: (tmp_path / "out" / name / "SKILL.md").read_text() for name in skills.NAMES}


def test_the_repository_skills_are_what_their_settings_write(tmp_path):
    """skills/ holds the worked examples; an edit belongs in a template or the settings."""
    assert skills.main(["--settings", str(REPOSITORY / "skills/example-settings.yaml"),
                        "--out", str(tmp_path)]) == 0
    for name in skills.NAMES:
        assert (tmp_path / name / "SKILL.md").read_bytes() == \
            (REPOSITORY / "skills" / name / "SKILL.md").read_bytes(), name


# {what a setting switches: what only a corpus that has it is told}
GUIDANCE = {
    "issue_journal": ("Issue cards", "journal", "prior issue"),
    "records": ("get_record", "find_records"),
    "schema_cards": ("find_db_objects",),
    "assets": ("get_asset",),
}


@pytest.mark.parametrize("setting", GUIDANCE)
def test_a_switched_off_behaviour_is_in_no_skill(setting, tmp_path):
    on = "".join(built(tmp_path / "on", **{setting: True}).values())
    off = "".join(built(tmp_path / "off", **{setting: False}).values())
    for words in GUIDANCE[setting]:
        assert words in on
        assert words not in off


@pytest.mark.parametrize("regimes", [None, "", "  "])
def test_a_corpus_without_regimes_is_told_of_none(regimes, tmp_path):
    texts = built(tmp_path, **({} if regimes is None else {"regimes": regimes}))
    for name, text in texts.items():
        assert "regime" not in text, name
        assert "product/platform" in text, name


def test_a_corpus_with_regimes_is_told_never_to_blend_them(tmp_path):
    for name, text in built(tmp_path, regimes="Wave and waveless sites differ.").items():
        assert "regime/product/platform" in text, name
        if name == "hive":
            assert "Wave and waveless sites differ." in text


def test_asset_guidance_is_off_unless_a_corpus_asks(tmp_path):
    assert "get_asset" not in "".join(built(tmp_path).values())


def test_a_read_only_connector_is_told_to_open_no_objective(tmp_path):
    for name, text in built(tmp_path, tracking="none").items():
        assert "start_objective" not in text, name
        if name != "hive":
            assert "objective" in text.split("## Non-negotiables")[1], name


@pytest.mark.parametrize(("tracking", "noted"), [("notes", True), ("courses", False)])
def test_notes_on_diagnoses_and_plans_are_their_own_setting(tracking, noted, tmp_path):
    texts = built(tmp_path, tracking=tracking)
    assert ("## Tracking (light)" in texts["diagnose-an-issue"]) is noted
    assert ("## Tracking (light)" in texts["plan-an-implementation"]) is noted


# Training progress is saved by the learning tools; a connector without them teaches the topic
# and saves nothing. The work ledger no longer takes quiz results.
@pytest.mark.parametrize("tracking", ["notes", "courses", "none"])
def test_a_topic_is_tracked_by_the_learning_tools_or_not_at_all(tracking, tmp_path):
    text = built(tmp_path, tracking=tracking)["learn-a-topic"]
    for tool in ("get_learning_progress", "get_due_practice", "record_practice_mark",
                 "record_lesson_progress"):
        assert f"`{tool}`" in text
    assert "nothing can be saved or resumed" in text
    assert "start_objective" not in text and "record_quiz_result" not in text


@pytest.mark.parametrize("settings", [
    {}, {"issue_journal": False}, {"tracking": "none"},
    {"issue_journal": False, "records": False, "schema_cards": False, "tracking": "courses"},
])
def test_any_setting_writes_skills_the_server_takes(settings, tmp_path):
    texts = built(tmp_path, connector="Widget Hive", **settings)
    assert sorted(uri.split("/")[2] for uri in load_skills(tmp_path / "out").skills) == \
        sorted(skills.NAMES)
    for name, text in texts.items():
        assert "{{" not in text and "\n\n\n" not in text, name
        # The connector goes by this corpus's name wherever a skill names it.
        assert "Hive" not in text.replace("Widget Hive", ""), name
        steps = [int(line.split(".")[0]) for line in text.split("## Playbook")[-1].split("\n## ")[0]
                 .splitlines() if line[:1].isdigit()] if "## Playbook" in text else []
        assert steps == list(range(1, len(steps) + 1)), name


def test_a_corpus_adds_its_own_description_and_sections(tmp_path):
    write(tmp_path, "corpus/extra/contradictions.md",
          "## Contradictions\nWhen two widgets disagree, say so.\n")
    texts = built(tmp_path, skills={
        "hive": {"extra": ["extra/contradictions.md"]},
        "diagnose-an-issue": {"description": 'Use for a jam: "why did it stop".',
                              "extra": ["extra/contradictions.md"]}})
    assert texts["hive"].endswith("## Contradictions\nWhen two widgets disagree, say so.\n")
    diagnose = texts["diagnose-an-issue"]
    assert diagnose.index("## Contradictions") < diagnose.index("## Non-negotiables")
    assert yaml.safe_load(diagnose.split("---\n")[1])["description"] == \
        'Use for a jam: "why did it stop".'
    assert "Contradictions" not in texts["learn-a-topic"]


@pytest.mark.parametrize(("settings", "message"), [
    ({"skills": {"hive": {"extra": ["none.md"]}}}, "'none.md' is not a file"),
    ({"skills": {"hive": {"extra": ["../outside.md"]}}}, "is not a file beside"),
    ({"skills": {"hive": {"extra": [""]}}}, "is not a file beside"),
    ({"skills": {"hive": {"description": "x" * 1025}}}, "1 to 1024 characters"),
    ({"skills": {"hive": {"description": "   "}}}, "1 to 1024 characters"),
    ({"skills": {"another": {}}}, "skills.another"),
    ({"isue_journal": False}, "isue_journal"),
    ({"tracking": "some"}, "tracking"),
])
def test_settings_that_cannot_be_obeyed_write_nothing(settings, message, tmp_path):
    write(tmp_path, "outside.md", "private")
    with pytest.raises(SystemExit) as refused:
        built(tmp_path, **settings)
    assert message in str(refused.value)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_settings_path_names_the_flag(value, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as refused:
        skills.main(["--settings", value, "--out", str(tmp_path / "out")])
    assert refused.value.code == 2
    assert "--settings is empty" in capsys.readouterr().err


@pytest.mark.parametrize(("argv", "setting"), [
    ([], "CORPUS_DIR"), (["--root", ""], "--root")])
def test_a_missing_corpus_path_names_the_setting(argv, setting, tmp_path, monkeypatch):
    monkeypatch.delenv("CORPUS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    write(tmp_path, "corpus-skills.yaml", "product: Decoy\n")
    with pytest.raises(SystemExit, match=setting):
        skills.main([*argv, "--out", str(tmp_path / "out")])


def test_an_empty_out_path_writes_nothing(tmp_path, monkeypatch, capsys):
    write(tmp_path, "corpus/corpus-skills.yaml", "product: Widget Manager\n")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as refused:
        skills.main(["--root", str(tmp_path / "corpus"), "--out", ""])
    assert refused.value.code == 2
    assert "--out is empty" in capsys.readouterr().err
    assert not list(tmp_path.glob("*/SKILL.md"))


def test_the_example_settings_of_a_corpus_write_its_skills(tmp_path):
    examples = REPOSITORY / "examples/corpus-skills.yaml"
    assert skills.main(["--settings", str(examples), "--out", str(tmp_path)]) == 0
    assert len(load_skills(tmp_path).skills) == 4


def test_a_missing_settings_file_names_the_flag(tmp_path):
    path = tmp_path / "gone.yaml"
    with pytest.raises(SystemExit) as refused:
        skills.main(["--settings", str(path), "--out", str(tmp_path / "out")])
    assert str(refused.value) == f"--settings {path}: there is no such file"


def test_an_out_path_that_is_a_file_names_the_flag(tmp_path):
    taken = write(tmp_path, "taken", "keep")
    write(tmp_path, "corpus/corpus-skills.yaml", "product: Widget Manager\n")
    with pytest.raises(SystemExit) as refused:
        skills.main(["--root", str(tmp_path / "corpus"), "--out", str(taken)])
    assert str(refused.value).startswith(f"--out {taken}: the skills cannot be written")
    assert taken.read_text() == "keep"


def test_a_section_that_is_not_text_is_refused_by_name(tmp_path):
    (tmp_path / "corpus").mkdir()
    (tmp_path / "corpus/own.md").write_bytes(b"\xff\xfe")
    with pytest.raises(SystemExit, match="own.md: cannot be read"):
        built(tmp_path, skills={"hive": {"extra": ["own.md"]}})
    assert not (tmp_path / "out").exists()
