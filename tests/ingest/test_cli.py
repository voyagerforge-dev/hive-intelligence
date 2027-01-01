import json
from importlib.metadata import version

import pytest

from hive.ingest.cli import default_jobs_dir, main
from tests.ingest import builders as b


def test_scan_then_coverage(tmp_path, capsys):
    b.write(tmp_path / "in" / "a.one", b.ONENOTE)
    jobs = str(tmp_path / "jobs")
    assert main(["--jobs-dir", jobs, "scan", str(tmp_path / "in")]) == 0
    scanned = json.loads(capsys.readouterr().out)
    assert scanned["files"] == 1
    assert scanned["states"] == {"claimed": 0, "ambiguous": 0, "unhandled": 1, "excluded": 0}
    assert main(["--jobs-dir", jobs, "coverage", scanned["job"]]) == 0
    assert json.loads(capsys.readouterr().out) == scanned


def test_a_refusal_exits_nonzero_and_says_why(tmp_path, capsys):
    assert main(["--jobs-dir", str(tmp_path / "jobs"), "scan", str(tmp_path / "nowhere")]) == 1
    assert "does not exist" in capsys.readouterr().err


def test_a_job_store_that_cannot_be_written_is_a_refusal(tmp_path, capsys):
    b.write(tmp_path / "in" / "a.txt", "a")
    blocker = b.write(tmp_path / "file", "x")
    assert main(["--jobs-dir", str(blocker / "jobs"), "scan", str(tmp_path / "in")]) == 1
    assert "error:" in capsys.readouterr().err


def test_version_names_the_distribution(capsys):
    with pytest.raises(SystemExit) as stop:
        main(["--version"])
    assert stop.value.code == 0
    assert version("vf-hive") in capsys.readouterr().out


def test_the_default_job_store_is_under_the_state_home(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert default_jobs_dir() == tmp_path / "hive-ingest" / "jobs"
    monkeypatch.setenv("XDG_STATE_HOME", "")
    assert default_jobs_dir().is_absolute()


def test_an_empty_jobs_dir_option_is_refused(tmp_path, capsys):
    assert main(["--jobs-dir", "", "scan", str(tmp_path)]) == 1
    assert "--jobs-dir" in capsys.readouterr().err


def test_the_ladder_from_the_command_line(tmp_path, capsys):
    b.excel(tmp_path / "in" / "old.xls", None)
    jobs = ["--jobs-dir", str(tmp_path / "jobs")]

    def run(*arguments):
        assert main([*jobs, *arguments]) == 0
        return json.loads(capsys.readouterr().out)

    job = run("scan", str(tmp_path / "in"))["job"]
    run("decide", job)
    (waiting,) = run("pending", job)["decisions"]
    run("answer", job, waiting["id"], "none", "--reason", "not for ingest")
    (item,) = run("queue", job)["items"]
    run("settle", job, item["id"], "exclude", "--reason", "an old copy")
    covered = run("coverage", job)
    assert covered["states"]["excluded"] == 1 and covered["decided_by"]["person"] == 1


def test_a_run_that_needs_a_key_it_cannot_get_says_so(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("HIVE_INGEST_TYPESAFE_API_KEY", raising=False)
    b.write(tmp_path / "in" / "a.csv", "Gadget,Cog\n1,2\n")
    jobs = ["--jobs-dir", str(tmp_path / "jobs")]
    assert main([*jobs, "scan", str(tmp_path / "in")]) == 0
    job = json.loads(capsys.readouterr().out)["job"]
    assert main([*jobs, "decide", job]) == 1
    err = capsys.readouterr().err
    assert "HIVE_INGEST_TYPESAFE_API_KEY" in err
    assert "sops exec-env <voyagerforge-infra>/secrets/voyager-desk/typesafe-hive.enc.env '<command>'" in err
    assert "pass" not in err


# Intent, from the request for a corpus store: ingest writes its jobs, with their records
# and run logs, into the store.
def test_with_a_store_every_job_lives_in_it(tmp_path, monkeypatch, capsys):
    (tmp_path / "store").mkdir()
    monkeypatch.setenv("CORPUS_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    b.write(tmp_path / "in" / "a.one", b.ONENOTE)
    assert main(["scan", str(tmp_path / "in")]) == 0
    job = json.loads(capsys.readouterr().out)["job"]
    assert (tmp_path / "store/data/ingest-runs" / job / "ledger.jsonl").is_file()
    assert not (tmp_path / "state").exists()

    outside = str(tmp_path / "jobs")
    assert main(["--jobs-dir", outside, "scan", str(tmp_path / "in")]) == 1
    assert "CORPUS_STORE_DIR" in capsys.readouterr().err
    assert not (tmp_path / "jobs").exists()


def test_a_missing_store_refuses_by_name(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CORPUS_STORE_DIR", str(tmp_path / "absent"))
    assert main(["scan", str(tmp_path)]) == 1
    assert "CORPUS_STORE_DIR" in capsys.readouterr().err
    assert not (tmp_path / "absent").exists()
