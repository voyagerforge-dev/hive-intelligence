import socket

import pytest

from hive.ingest.docling import (
    ConversionError,
    ConverterUnavailable,
    DoclingReader,
    DoclingServe,
    LocalDocling,
)
from tests.ingest.doclingjson import Doc
from tests.ingest.fake_docling import FakeServe, fake_local, serving


def widget(text="hello") -> dict:
    doc = Doc()
    doc.text(text)
    return doc.json()


def closed_port() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


def local(tmp_path, document=None, fail="", version="2.156.0"):
    command, log = fake_local(tmp_path / "local", document or widget("from local"), fail)
    return LocalDocling(command=command, version=lambda: version), log


def no_local():
    return LocalDocling(version=lambda: None)


def test_the_server_converts_and_the_document_comes_back_whole():
    with serving(FakeServe(widget(), pending_polls=2)) as fake:
        result = DoclingReader(DoclingServe(fake.url), no_local()).convert(b"PK-bytes", "docx")
    assert result.document == widget()
    assert (result.status, result.errors) == ("success", ())
    assert result.converter == {"via": "docling-serve", "url": fake.url, "docling": "2.156.0"}
    (upload,) = fake.received
    assert upload["data"] == b"PK-bytes"
    # The file's own name stays on this machine.
    assert upload["filename"] == "source.docx"
    assert upload["to_formats"] == "json"
    assert upload["image_export_mode"] == "embedded"


@pytest.mark.parametrize(("fmt", "forced"), [("docx", None), ("png", "true"), ("jpeg", "true")])
def test_pictures_are_classified_and_a_picture_file_is_read_by_ocr(fmt, forced):
    with serving(FakeServe(widget(), pending_polls=0)) as fake:
        DoclingReader(DoclingServe(fake.url), no_local()).convert(b"bytes", fmt)
    (upload,) = fake.received
    assert upload["do_picture_classification"] == "true"
    assert upload.get("force_ocr") == forced


def test_the_api_key_goes_with_every_request():
    with serving(FakeServe(widget())) as fake:
        DoclingReader(DoclingServe(fake.url, api_key="widget-key"), no_local()).convert(b"x", "pdf")
    assert fake.keys and set(fake.keys) == {"widget-key"}


def test_a_partial_success_keeps_its_errors():
    with serving(FakeServe(widget(), status="partial_success", errors=("page 3 broke",))) as fake:
        result = DoclingReader(DoclingServe(fake.url), no_local()).convert(b"x", "pdf")
    assert (result.status, result.errors) == ("partial_success", ("page 3 broke",))


def test_no_server_configured_means_the_local_docling(tmp_path):
    here, log = local(tmp_path)
    result = DoclingReader(None, here).convert(b"1234", "pptx")
    assert result.document == widget("from local")
    assert result.converter == {"via": "local", "docling": "2.156.0",
                                "fallback_reason": "no docling-serve URL is configured"}
    assert '"source": "source.pptx", "size": 4' in log.read_text()


@pytest.mark.parametrize(("fake", "reason"), [
    (FakeServe(widget(), version="2.80.0"), "runs Docling 2.80.0, older than 2.155.0"),
    (FakeServe(widget(), task_status="failure"), "the task broke"),
    (FakeServe(widget(), status="failure", errors=("cannot read",)), "cannot read"),
    (FakeServe({"schema_name": "Other"}), "no DoclingDocument"),
    (FakeServe(Doc(version="2.0.0").json()), "DoclingDocument version 2.0.0"),
])
def test_a_server_that_cannot_do_the_job_falls_back_and_says_why(tmp_path, fake, reason):
    here, _ = local(tmp_path)
    with serving(fake):
        result = DoclingReader(DoclingServe(fake.url), here).convert(b"x", "docx")
    assert result.converter["via"] == "local"
    assert reason in result.converter["fallback_reason"]


def test_an_old_server_is_never_sent_the_file(tmp_path):
    here, _ = local(tmp_path)
    with serving(FakeServe(widget(), version="2.80.0")) as fake:
        DoclingReader(DoclingServe(fake.url), here).convert(b"x", "docx")
    assert fake.received == []


@pytest.mark.parametrize("version", ["2.155.0", "2.156.0", "3.0.0"])
def test_a_server_at_the_oldest_release_or_later_converts(version):
    with serving(FakeServe(widget(), version=version)) as fake:
        result = DoclingReader(DoclingServe(fake.url), no_local()).convert(b"x", "docx")
    assert result.converter == {"via": "docling-serve", "url": fake.url, "docling": version}


def test_a_server_just_below_the_oldest_release_is_refused_with_the_reason():
    refusal = r"it runs Docling 2\.154\.9, older than 2\.155\.0"
    with (serving(FakeServe(widget(), version="2.154.9")) as fake,
          pytest.raises(ConverterUnavailable, match=refusal)):
        DoclingReader(DoclingServe(fake.url), no_local()).require()
    assert fake.received == []


def test_the_local_docling_has_the_same_oldest_release(tmp_path):
    here, _ = local(tmp_path, version="2.155.0")
    assert DoclingReader(None, here).convert(b"x", "docx").converter["docling"] == "2.155.0"
    with pytest.raises(ConverterUnavailable,
                       match=r"local Docling 2\.154\.9 is older than 2\.155\.0"):
        DoclingReader(None, LocalDocling(version=lambda: "2.154.9")).require()


def test_an_unreachable_server_falls_back(tmp_path):
    here, _ = local(tmp_path)
    result = DoclingReader(DoclingServe(closed_port()), here).convert(b"x", "docx")
    assert result.converter["via"] == "local"
    assert "docling-serve" in result.converter["fallback_reason"]


def test_a_task_that_never_ends_times_out(tmp_path):
    with serving(FakeServe(widget(), pending_polls=10**9)) as fake:
        reader = DoclingReader(DoclingServe(fake.url, timeout_s=0.3), no_local())
        with pytest.raises(ConversionError, match="did not finish"):
            reader.convert(b"x", "docx")


def test_the_local_process_imports_from_the_same_places_as_this_one(tmp_path, monkeypatch):
    package = tmp_path / "docling"
    package.mkdir()
    (package / "__init__.py").write_text("raise ImportError('found on PYTHONPATH')")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    with pytest.raises(ConversionError, match="found on PYTHONPATH"):
        LocalDocling(version=lambda: "2.156.0").convert(b"x", "docx")


def test_when_both_fail_both_reasons_are_given(tmp_path):
    here, _ = local(tmp_path, fail="local broke")
    with pytest.raises(ConversionError) as failure:
        DoclingReader(DoclingServe(closed_port()), here).convert(b"x", "docx")
    assert "docling-serve" in str(failure.value) and "local broke" in str(failure.value)


@pytest.mark.parametrize("version", [None, "2.80.0"])
def test_with_no_usable_converter_the_run_is_refused(version):
    reader = DoclingReader(None, LocalDocling(version=lambda: version))
    with pytest.raises(ConverterUnavailable) as refusal:
        reader.require()
    assert "--docling-url" in str(refusal.value)
    assert "vf-hive[local-docling]" in str(refusal.value)
    with pytest.raises(ConverterUnavailable):
        reader.convert(b"x", "docx")


def test_a_down_server_with_no_local_docling_is_refused_before_any_file():
    with pytest.raises(ConverterUnavailable, match="docling-serve"):
        DoclingReader(DoclingServe(closed_port()), no_local()).require()


@pytest.mark.parametrize("url", ["docling.invalid:5001", "ftp://docling.invalid", "http://"])
def test_a_url_that_is_not_a_url_is_refused_by_the_setting_name(url):
    with pytest.raises(ConverterUnavailable, match="--docling-url"):
        DoclingServe(url)


def test_a_proxy_from_the_environment_never_gets_the_file(monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, closed_port())
    with serving(FakeServe(widget())) as fake:
        result = DoclingReader(DoclingServe(fake.url), no_local()).convert(b"x", "docx")
    assert result.converter["via"] == "docling-serve"
