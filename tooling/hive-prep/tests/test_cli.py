import pytest
import yaml
from click.testing import CliRunner

from hiveprep.cli import cli

# These invoke the deprecated hiveprep CLI; tests/test_deprecation.py asserts the warning.
pytestmark = pytest.mark.filterwarnings("ignore:hive-prep is deprecated:DeprecationWarning")


def test_cli_lists_sovereign_commands():
    out = CliRunner().invoke(cli, ["--help"]).output
    for cmd in ["scan", "dups", "validate-plan", "dedup-formats", "normalize",
                "route", "transform", "stamp", "validate-atomic"]:
        assert cmd in out
    # decommissioned commands must NOT exist
    for gone in ["stage", "stage-source", "promote"]:
        assert gone not in out


def test_validate_atomic_on_fixture(tmp_path):
    d = tmp_path / "atomic"; d.mkdir()
    (d / "a.md").write_text('---\ntitle: "A"\nslug: a\nplatform: PLATFORM\nproduct: WIDGETS\n'
                            'version: "2013"\ndoc_type: functional-flow\nstatus: active\n---\n\nBody\n')
    r = CliRunner().invoke(cli, ["validate-atomic", str(d)])
    assert r.exit_code == 0 and "0 errors" in r.output


def _plan(tmp_path):
    plan = tmp_path / "plan.yaml"
    plan.write_text("scope: receiving\ncorpus_root: .\nsubtree: ''\n"
                    "include:\n  - path: a/foo.docx\n    product: WIDGETS\n"
                    "    platform: PLATFORM\n    version: '2024'\n"
                    "    doc_type: config-guide\nexclude: []\n")
    return plan


def _atomic_document(directory):
    directory.mkdir(parents=True, exist_ok=True)
    doc = directory / "receiving.md"
    doc.write_text("---\ntitle: Receiving\nslug: widgets-a-foo\n"
                   "platform: REVIEWED\nstatus: active\n---\n"
                   "Receive stock against a purchase order.\n")
    return doc


@pytest.fixture
def stamp_scope(tmp_path, monkeypatch):
    from hiveprep.config import get_settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ATOMIC_DIR", raising=False)
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@pytest.mark.parametrize("invalid", ["missing", "file"])
def test_stamp_refuses_an_invalid_atomic_dir_and_blames_the_flag(stamp_scope,
                                                                monkeypatch, invalid):
    """Project path rule: a bad explicit directory must not silently stamp zero files."""
    doc = _atomic_document(stamp_scope / "other-corpus")
    before = doc.read_bytes()
    monkeypatch.setenv("ATOMIC_DIR", str(doc.parent))
    bad = stamp_scope / invalid
    if invalid == "file":
        bad.write_text("not a directory")

    r = CliRunner().invoke(cli, ["stamp", "--plan", str(_plan(stamp_scope)),
                                "--atomic", str(bad)])

    assert r.exit_code != 0
    assert "--atomic" in r.output
    assert "ATOMIC_DIR=" not in r.output
    assert doc.read_bytes() == before


@pytest.mark.parametrize("setting", ["environment", "dotenv", "unset", "blank", "missing"])
def test_stamp_requires_explicit_scope_regardless_of_settings(stamp_scope, monkeypatch, setting):
    """Explicit-scope request: neither hive-gen's setting nor a default authorizes writes."""
    docs = [_atomic_document(stamp_scope / "other-corpus"),
            _atomic_document(stamp_scope / "hive-work" / "atomic"),
            _atomic_document(stamp_scope)]
    before = [doc.read_bytes() for doc in docs]
    if setting == "environment":
        monkeypatch.setenv("ATOMIC_DIR", str(docs[0].parent))
    elif setting == "dotenv":
        (stamp_scope / ".env").write_text(f"ATOMIC_DIR={docs[0].parent}\n")
    elif setting == "blank":
        monkeypatch.setenv("ATOMIC_DIR", "")
    elif setting == "missing":
        monkeypatch.setenv("ATOMIC_DIR", str(stamp_scope / "gone"))

    r = CliRunner().invoke(cli, ["stamp", "--plan", str(_plan(stamp_scope))])

    assert r.exit_code != 0
    assert "--atomic" in r.output
    assert [doc.read_bytes() for doc in docs] == before


@pytest.mark.parametrize("blank", ["", "   "])
def test_stamp_refuses_a_blank_atomic_dir_rather_than_stamping_the_working_directory(
        stamp_scope, monkeypatch, blank):
    """Explicit-scope request: blank --atomic must not select ATOMIC_DIR or Path('.')."""
    docs = [_atomic_document(stamp_scope), _atomic_document(stamp_scope / "other-corpus")]
    before = [doc.read_bytes() for doc in docs]
    monkeypatch.setenv("ATOMIC_DIR", str(docs[1].parent))

    r = CliRunner().invoke(cli, ["stamp", "--plan", str(_plan(stamp_scope)), "--atomic", blank])

    assert r.exit_code != 0
    assert "--atomic" in r.output
    assert [doc.read_bytes() for doc in docs] == before


def test_stamp_only_writes_the_explicit_scope(stamp_scope, monkeypatch):
    """Explicit-scope request: the flag selects writes, preserving repeat/overwrite behavior."""
    selected = _atomic_document(stamp_scope / "selected")
    other = _atomic_document(stamp_scope / "other-corpus")
    other_before = other.read_bytes()
    unmatched = selected.parent / "unmatched.md"
    unmatched.write_text("---\nslug: widgets-other\n---\nUnrelated instructions.\n")
    unmatched_before = unmatched.read_bytes()
    monkeypatch.setenv("ATOMIC_DIR", str(other.parent))
    (stamp_scope / ".env").write_text(f"ATOMIC_DIR={other.parent}\n")
    args = ["stamp", "--plan", str(_plan(stamp_scope)), "--atomic", str(selected.parent)]

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    assert "1 files stamped" in result.output
    metadata = yaml.safe_load(selected.read_text().split("---", 2)[1])
    assert metadata == {"title": "Receiving", "slug": "widgets-a-foo", "platform": "REVIEWED",
                        "status": "active", "product": "WIDGETS", "version": "2024",
                        "doc_type": "config-guide", "source_doc": "a/foo.docx"}
    stamped = selected.read_bytes()
    repeat = CliRunner().invoke(cli, args)
    assert repeat.exit_code == 0, repeat.output
    assert "0 files stamped" in repeat.output
    assert selected.read_bytes() == stamped

    overwrite = CliRunner().invoke(cli, [*args, "--overwrite"])
    assert overwrite.exit_code == 0, overwrite.output
    assert yaml.safe_load(selected.read_text().split("---", 2)[1])["platform"] == "PLATFORM"
    assert other.read_bytes() == other_before
    assert unmatched.read_bytes() == unmatched_before


# --- a product-less include is refused, not crashed on -------------------------------
# `product` leads every slug, so `assign_slugs` refuses an include without one. That
# refusal reaches an operator through route/transform/stamp, and each must present it the
# way every other operator-facing refusal here does: the message alone, no traceback.

def _product_less_plan(tmp_path):
    plan = tmp_path / "plan.yaml"
    plan.write_text(f"scope: s\ncorpus_root: {tmp_path}\nsubtree: ''\n"
                    "include:\n"
                    "  - path: w/Work Order.pdf\n"
                    "    doc_type: functional-flow\n"
                    "exclude: []\n")
    return plan


def _assert_clean_refusal(result):
    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit), "the exception escaped the command"
    assert "w/Work Order.pdf" in result.output and "product" in result.output
    assert "validate-plan" in result.output
    assert "Traceback" not in result.output


def test_route_refuses_a_product_less_include_without_a_traceback(tmp_path, monkeypatch):
    from hiveprep.config import get_settings
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()

    r = CliRunner().invoke(cli, ["route", "--plan", str(_product_less_plan(tmp_path))])

    get_settings.cache_clear()
    _assert_clean_refusal(r)


def test_transform_refuses_a_product_less_include_without_a_traceback(tmp_path, monkeypatch):
    from hiveprep.config import get_settings
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()

    r = CliRunner().invoke(cli, ["transform", "--plan", str(_product_less_plan(tmp_path))])

    get_settings.cache_clear()
    _assert_clean_refusal(r)


def test_stamp_refuses_a_product_less_include_without_a_traceback(tmp_path, monkeypatch):
    from hiveprep.config import get_settings
    atomic = tmp_path / "atomic"
    atomic.mkdir()
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()

    r = CliRunner().invoke(cli, ["stamp", "--plan", str(_product_less_plan(tmp_path)),
                                "--atomic", str(atomic)])

    get_settings.cache_clear()
    _assert_clean_refusal(r)


# --------------------------------------------------------------------------
# `--version`'s whole job is to answer from installed distribution metadata.
# `click.version_option()` with no `package_name` looks that up under the
# *module* name, `hiveprep`, and this distribution is `vf-hive-prep`, so in an
# editable install - where nothing maps the module back to a distribution - it
# raised `RuntimeError: 'hiveprep' is not installed` for anyone who ran it.
# `CliRunner` exercises the same lookup; what it cannot vouch for is the
# console entry point, which is the command that ships, so this runs it in a
# subprocess - a green unit test over a broken installed command is exactly the
# false positive this guards.
# --------------------------------------------------------------------------

def test_version_answers_through_the_installed_console_entry_point():
    import shutil
    import subprocess
    import sys
    from importlib.metadata import version
    from pathlib import Path

    # The interpreter's own bin directory, and only there: the binary under test and the
    # metadata it is asserted against must come from one environment.
    bindir = str(Path(sys.executable).parent)
    exe = shutil.which("hiveprep", path=bindir)
    assert exe, "hiveprep console script is not installed in this environment"
    # check=False: the exit code is the assertion, and raising here would hide the
    # stderr that says which lookup failed. timeout: a regression must fail, not hang.
    r = subprocess.run([exe, "--version"], capture_output=True, text=True, check=False,
                       timeout=60)

    assert r.returncode == 0, f"hiveprep --version exited {r.returncode}: {r.stderr}"
    assert "Traceback" not in r.stderr, r.stderr
    assert version("vf-hive-prep") in r.stdout, r.stdout
