"""Three workflow prompts. Each is a static recipe: getting one reads and calls nothing.

The same text is served by ``bay_docs_read(slug="recipe:...")`` for clients without
prompts.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from bay_cli.mcp.config import SAFE_IDENT_RE
from bay_cli.mcp.knowledge import RECIPES
from bay_cli.mcp.protocol import ERR_INVALID_PARAMS, JsonRpcError
from bay_cli.mcp.registry import McpRegistry, PromptArgument, PromptRenderer, PromptSpec

_MAX_ARG_CHARS: Final = 64

_ENV: Final = PromptArgument("env", "Environment, such as production")


def _render(recipe: str) -> PromptRenderer:
    def render(args: Mapping[str, str]) -> str:
        # The values land inside instructions for a model, so only plain names pass.
        for name, value in args.items():
            if value and (len(value) > _MAX_ARG_CHARS or not SAFE_IDENT_RE.fullmatch(value)):
                raise JsonRpcError(
                    ERR_INVALID_PARAMS,
                    f"{name} must be a name: letters, digits, '.', '_' and '-'",
                )
        return RECIPES[recipe].build(args)

    return render


def register(registry: McpRegistry) -> None:
    prompts = (
        ("bay_deploy", "deploy", (PromptArgument("project", "Project name"), _ENV)),
        ("bay_debug", "debug", (PromptArgument("service", "Service name"), _ENV)),
        (
            "bay_author_toml",
            "bay-toml",
            (PromptArgument("app_type", "web, image, worker or internal"),),
        ),
    )
    for name, recipe, arguments in prompts:
        registry.add_prompt(
            PromptSpec(
                name=name,
                description=f"{RECIPES[recipe].summary}.",
                render=_render(recipe),
                arguments=arguments,
                min_mode="knowledge",
                scrub_exempt=True,
            )
        )
