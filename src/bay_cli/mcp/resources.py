"""Bay's docs as MCP resources and as a skill of the MCP Skills extension."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from bay_cli.mcp.config import McpConfig
from bay_cli.mcp.knowledge import default_store
from bay_cli.mcp.registry import (
    McpRegistry,
    ResourceReader,
    ResourceSpec,
    ResourceTemplateSpec,
    SkillSpec,
    TemplateReader,
)

SKILL_RESOURCE_URI: Final = "bay://skill"
SKILL_URI: Final = "skill://bay/SKILL.md"
#: Where the relative ``docs/...`` links of ``SKILL.md`` resolve to.
SKILL_DOCS_PREFIX: Final = "skill://bay/docs/"

_JSON: Final = "application/json"
_MARKDOWN: Final = "text/markdown"


def register(registry: McpRegistry) -> None:
    static: tuple[tuple[str, str, str, ResourceReader, str], ...] = (
        (
            SKILL_RESOURCE_URI,
            "bay",
            "How to operate Bay: rules, commands, and a map of the docs.",
            lambda _config: default_store().skill_text(),
            _MARKDOWN,
        ),
        (
            SKILL_URI,
            "bay",
            "The Bay skill file.",
            lambda _config: default_store().skill_text(),
            _MARKDOWN,
        ),
        (
            "bay://docs/index",
            "docs-index",
            "Home page of the Bay documentation.",
            lambda _config: default_store().read_doc("index"),
            _MARKDOWN,
        ),
        (
            "bay://glossary",
            "glossary",
            "Bay's words and what they mean.",
            lambda _config: default_store().read_glossary(),
            _MARKDOWN,
        ),
        (
            "bay://schemas/index",
            "schemas-index",
            "The JSON Schemas of Bay's files and outputs.",
            lambda _config: default_store().schemas_index(),
            _JSON,
        ),
        (
            "bay://alerts/registry",
            "alerts",
            "Every alert Bay can emit.",
            lambda _config: default_store().read_alerts(),
            _MARKDOWN,
        ),
    )
    for uri, name, description, read, mime_type in static:
        registry.add_resource(
            ResourceSpec(
                uri=uri,
                name=name,
                description=description,
                read=read,
                mime_type=mime_type,
                min_mode="knowledge",
                scrub_exempt=True,
            )
        )

    def read_doc(values: Mapping[str, str], _config: McpConfig) -> str:
        return default_store().read_doc(values["slug"])

    templates: tuple[tuple[str, str, str, TemplateReader, str], ...] = (
        (
            "bay://docs/{slug}",
            "doc",
            "One Bay doc by flat slug, such as plan or adr-002-log-archival.",
            read_doc,
            _MARKDOWN,
        ),
        (
            # `+` lets one value span folders: docs link to `adr/001-....md`.
            SKILL_DOCS_PREFIX + "{+slug}",
            "skill-doc",
            "One file of the skill's docs folder, by its relative path.",
            read_doc,
            _MARKDOWN,
        ),
        (
            "bay://schemas/{name}",
            "schema",
            "One JSON Schema, such as bay_toml, bay_fleet or plan.",
            lambda values, _config: default_store().read_schema(values["name"]),
            _JSON,
        ),
    )
    for uri_template, name, description, template_read, mime_type in templates:
        registry.add_resource_template(
            ResourceTemplateSpec(
                uri_template=uri_template,
                name=name,
                description=description,
                read=template_read,
                mime_type=mime_type,
                min_mode="knowledge",
                scrub_exempt=True,
            )
        )

    registry.add_skill(
        SkillSpec(
            name="bay",
            uri=SKILL_URI,
            files=tuple(SKILL_DOCS_PREFIX + relative for relative in default_store().docs()),
            min_mode="knowledge",
        )
    )
