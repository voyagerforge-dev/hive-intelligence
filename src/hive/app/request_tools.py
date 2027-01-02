"""Connector tools that give the exact request text of a project's request recipes.

A project's recipe folder is `clients/<project>/requests/`, so the members who may read the
client folder are the ones who may build from it. The tools return text and send nothing.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from hive.core.corpus import within
from hive.core.mcp import refusals, tool_annotations
from hive.recipes import RecipeError
from hive.recipes.build import build, describe
from hive.recipes.load import Folder, load

REQUESTS = "requests"
NO_PROJECT = "You are not a member of a project with that name, or it has no request recipes."

Client = Annotated[str, Field(description="The project whose recipes to use, as list_request_recipes names it.")]
Recipe = Annotated[str, Field(description="A recipe id from list_request_recipes.")]
Variant = Annotated[str, Field(description="A variant id of that recipe.")]
Environment = Annotated[str, Field(description="An environment name. Empty takes the default one.")]


def project_folder(clients_dir: Path, client: str) -> Path | None:
    """The recipe folder of one project, or None when it has none. The tools and the requests
    page both read through here, so that neither can reach another project's recipes."""
    if client in ("", "..") or Path(client).name != client:
        return None
    folder = clients_dir / client / REQUESTS
    # A link out of the project's own folder, that folder itself included, would show recipes to the
    # wrong members. So only `clients_dir` is resolved: the project's name must survive in the path.
    try:
        if folder.is_dir() and within(folder, clients_dir.resolve() / client):
            return folder
    except (OSError, RuntimeError) as error:
        raise RecipeError(f"the recipe folder cannot be read ({type(error).__name__})") from None
    return None


def _listing(folder: Folder) -> dict:
    environments = folder.environments
    return {
        "recipes": [{
            "id": recipe["id"], "title": recipe["title"],
            "summary": " ".join(str(recipe.get("summary") or "").split()),
            "variants": [{"id": v["id"], "title": v.get("title", v["id"])} for v in recipe["variants"]],
        } for recipe in folder.recipes.values()],
        "environments": [{"name": env.name, "production": env.production,
                          "default": env.name == environments.default}
                         for env in environments.all.values()],
    }


def register_requests(mcp: MCPServer, clients_dir: str,
                      projects: Callable[[Context], Awaitable[frozenset[str]]]) -> None:
    root = Path(clients_dir).expanduser()

    async def folder_of(ctx: Context, client: str) -> Folder:
        # One answer for "no such project" and "not yours", so that a name tells nothing.
        if client not in await projects(ctx):
            raise ToolError(NO_PROJECT)
        with refusals(RecipeError):
            path = project_folder(root, client)
            if path is None:
                raise ToolError(NO_PROJECT)
            return await run_in_threadpool(load, path)

    @mcp.tool(title="List request recipes",
              annotations=tool_annotations("List request recipes", read_only=True, destructive=False,
                                           idempotent=True))
    async def list_request_recipes(ctx: Context, client: str = "") -> dict[str, Any]:
        """The request recipes of your projects: what test data each can make, and the
        environments a request can be built for. Call this before describe_request."""
        mine = await projects(ctx)
        if client and client not in mine:
            raise ToolError(NO_PROJECT)
        out = []
        for name in sorted(mine if not client else {client}):
            try:
                path = project_folder(root, name)
                if path is None:
                    continue
                out.append({"client": name, **_listing(await run_in_threadpool(load, path))})
            except RecipeError as error:
                out.append({"client": name, "problem": f"The recipes cannot be used: {error}"})
        if client and not out:
            raise ToolError(NO_PROJECT)
        return {"projects": out}

    @mcp.tool(title="Describe a request recipe",
              annotations=tool_annotations("Describe a request recipe", read_only=True,
                                           destructive=False, idempotent=True))
    async def describe_request(ctx: Context, client: Client, recipe: Recipe, variant: Variant,
                               environment: Environment = "") -> dict[str, Any]:
        """The values one recipe variant takes, what each is when you give none, and its steps.
        Ask the person for each required value with no default, and for each counter or setting."""
        folder = await folder_of(ctx, client)
        with refusals(RecipeError):
            return await run_in_threadpool(describe, folder, recipe, variant, environment)

    @mcp.tool(title="Build request text",
              annotations=tool_annotations("Build request text", read_only=True, destructive=False,
                                           idempotent=True))
    async def build_request(
        ctx: Context, client: Client, recipe: Recipe, variant: Variant,
        environment: Environment = "",
        values: Annotated[dict[str, Any] | None, Field(
            description=(
                'Field id to value. Omit a field or table column to use its default; pass "" or '
                "null (or [] for a list or table) to clear a pre-filled value. A table field "
                "takes a list of rows."
            ))] = None,
        counters: Annotated[dict[str, int] | None, Field(
            description="Counter prefix to the next free number, for new record ids.")] = None,
        settings: Annotated[dict[str, str] | None, Field(
            description="Setting name to value, such as a test customer.")] = None,
        steps: Annotated[dict[str, bool] | None, Field(
            description="Optional step id to on or off.")] = None,
        variables: Annotated[dict[str, str] | None, Field(
            description="Environment variable to value, for one the environment leaves empty.")] = None,
        view: Annotated[str, Field(
            description="`variables` keeps {{names}} for the API client; `values` fills them in.")] = "variables",
    ) -> dict[str, Any]:
        """The exact requests of a recipe variant for one environment, in the order to send them,
        with the checks to do first. Give the text to the person unchanged. This sends nothing."""
        folder = await folder_of(ctx, client)
        with refusals(RecipeError):
            return await run_in_threadpool(
                build, folder, recipe, variant, environment, values=values, counters=counters,
                settings=settings, steps=steps, variables=variables, view=view)
