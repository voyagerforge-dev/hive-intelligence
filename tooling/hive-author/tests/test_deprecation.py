"""hive-author is deprecated, and starting it has to say so where an operator can see it.

Source of the intent: the deprecation recorded in docs/deprecated.md#hive-author.
"""
from __future__ import annotations

from test_mcp_tool_safety import MockForge, _author_server


def test_starting_hiveauthor_shows_a_deprecation_warning(tmp_path):
    # The installed console script under Python's default warning filters: an in-process
    # `pytest.warns` would also pass for a warning those filters never print.
    with MockForge() as forge, _author_server(tmp_path, forge.port):
        pass
    assert (
        "DeprecationWarning: hive-author is deprecated and will be removed in a later release. "
        "The Hive App connector is the only supported write route."
    ) in (tmp_path / "hiveauthor.log").read_text()
