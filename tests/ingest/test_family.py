import pytest

from hive.ingest.family import version_family


@pytest.mark.parametrize(
    ("name", "version"),
    [
        ("Widget_Design.V.1.18.docx", "1.18"),
        ("Widget Design v1.2.docx", "1.2"),
        ("Widget Design - V2.0.docx", "2.0"),
        ("widget_design_V_1.3.docx", "1.3"),
        ("Widget Design ver 2.1 (001).docx", "2.1"),
        ("Widget Design Version 3 Draft.docx", "3"),
        ("Widget Design v1.4 - Copy.docx", "1.4"),
        ("Widget Design 2.5.docx", "2.5"),
        ("Widget Design v4 Final.pdf", "4"),
        ("Widget Design (2).docx", None),
        ("Widget Design_COPY.docx", None),
        ("Widget Design - 20260101.docx", None),
        ("Widget Design 2026-01-01.docx", None),
        ("Widget Design 01.02.2026.docx", None),
        ("Widget Design_updated.docx", None),
        ("Widget Design.docx", None),
    ],
)
def test_versions_of_one_document_share_a_family(name, version):
    assert version_family(name) == ("widget design", version)


@pytest.mark.parametrize(
    ("name", "family"),
    [
        ("Rollout Wave 2.docx", "rollout wave 2"),
        ("IPv4 notes.txt", "ipv4 notes"),
        ("v1.2.docx", "v1 2"),
        (".gitignore", "gitignore"),
        ("README", "readme"),
        ("Design v1.2 - appendix.docx", "design v1 2 appendix"),
    ],
)
def test_numbers_that_are_not_a_version_suffix_stay(name, family):
    assert version_family(name) == (family, None)
