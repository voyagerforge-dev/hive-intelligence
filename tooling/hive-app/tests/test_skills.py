from pathlib import Path

TOOLING = Path(__file__).parents[2]


def test_the_skills_module_is_the_same_in_hive_serve_and_hive_app():
    """Both servers serve Skills over MCP from one implementation, carried as two copies because
    the distributions share no dependency; a fix made in one copy must reach the other. hive-serve
    has the same test, because CI runs only the package whose files a change touches."""
    served = (TOOLING / "hive-serve" / "hiveserve" / "skills.py").read_bytes()
    assert (TOOLING / "hive-app" / "hiveapp" / "skills.py").read_bytes() == served
