"""What every Hive MCP server does the same way. Needs an extra that installs `mcp`."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations


def tool_annotations(title: str, *, read_only: bool, destructive: bool, idempotent: bool,
                     open_world: bool = False) -> ToolAnnotations:
    return ToolAnnotations(title=title, read_only_hint=read_only, destructive_hint=destructive,
                           idempotent_hint=idempotent, open_world_hint=open_world)


@contextmanager
def refusals(*kinds: type[BaseException]) -> Iterator[None]:
    """Raise a tool's refusal of `kinds` as a ToolError, the only words MCP 2 shows a caller."""
    try:
        yield
    except kinds as error:
        raise ToolError(str(error)) from None
