import shutil
from pathlib import Path

import pytest

SAMPLE = Path(__file__).resolve().parents[2] / "examples" / "requests"


@pytest.fixture
def folder_copy(tmp_path):
    """The shipped sample folder, copied so that a test can break one thing in it."""
    return Path(shutil.copytree(SAMPLE, tmp_path / "requests"))


def change(folder: Path, name: str, old: str, new: str) -> None:
    path = folder / name
    text = path.read_text()
    assert old in text, f"{name} no longer holds {old!r}"
    path.write_text(text.replace(old, new, 1))
