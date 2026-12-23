"""``bay_docs_search`` and ``bay_docs_read``: the docs for clients that only take tools."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from bay_cli.mcp.knowledge import SEARCH_SCOPES, default_store
from bay_cli.mcp.protocol import MAX_TOOL_CHARS
from bay_cli.mcp.registry import (
    READ_ONLY_ANNOTATIONS,
    McpRegistry,
    ToolContext,
    ToolOutput,
    ToolSpec,
)

DEFAULT_LIMIT: Final = 8
MAX_LIMIT: Final = 25
MIN_PAGE_CHARS: Final = 500
#: Room kept in a page for its footer.
_FOOTER_CHARS: Final = 160

_SEARCH_SCHEMA: Final[Mapping[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "query": {
            "type": "string",
            "maxLength": 500,
            "description": "Words to look for. Empty lists everything that can be read.",
        },
        "scope": {"type": "string", "enum": list(SEARCH_SCOPES), "default": "all"},
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_LIMIT,
            "default": DEFAULT_LIMIT,
        },
    },
}

_READ_SCHEMA: Final[Mapping[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["slug"],
    "properties": {
        "slug": {
            "type": "string",
            "minLength": 1,
            "maxLength": 200,
            "description": (
                "skill, glossary, alerts, a doc (plan, bay-toml, adr-002-log-archival, "
                "plan.md#anchor), schema:<name>, or recipe:deploy|debug|bay-toml."
            ),
        },
        "section": {
            "type": "string",
            "maxLength": 200,
            "description": "A heading or anchor. For skill, `full` reads all of it.",
        },
        "offset": {"type": "integer", "minimum": 0, "default": 0},
        "max_chars": {
            "type": "integer",
            "minimum": MIN_PAGE_CHARS,
            "default": MAX_TOOL_CHARS,
            "description": f"Page size, at most {MAX_TOOL_CHARS}.",
        },
    },
}


def page(text: str, offset: int, max_chars: int) -> str:
    """At most ``max_chars`` of ``text`` from ``offset``, with where to read on."""
    total = len(text)
    if offset and offset >= total:
        return f"[offset {offset} is past the end: the document has {total} characters]"
    if total - offset <= max_chars:
        return text[offset:]
    room = max_chars - _FOOTER_CHARS
    end = offset + room
    newline = text.rfind("\n", offset, end)
    if newline >= offset + room // 2:
        end = newline + 1
    return (
        f"{text[offset:end]}\n"
        f"[truncated: characters {offset}-{end} of {total}. Read on with offset={end}]"
    )


def _search(args: Mapping[str, Any], _context: ToolContext) -> ToolOutput:
    query = str(args.get("query", "")).strip()
    scope = str(args.get("scope", "all"))
    store = default_store()
    if not query:
        return ToolOutput(text=page(store.index(scope), 0, MAX_TOOL_CHARS))
    hits = store.search(query, scope=scope, limit=int(args.get("limit", DEFAULT_LIMIT)))
    payload: dict[str, Any] = {
        "ok": True,
        "query": query,
        "scope": scope,
        "hits": [hit.payload() for hit in hits],
    }
    payload["hint"] = (
        "Read a hit with bay_docs_read(slug=<its slug>)."
        if hits
        else 'No match. Try other words, or query="" for the index.'
    )
    return ToolOutput(payload=payload)


def _read(args: Mapping[str, Any], _context: ToolContext) -> ToolOutput:
    section = args.get("section")
    text = default_store().read(str(args["slug"]), None if not section else str(section))
    max_chars = min(int(args.get("max_chars", MAX_TOOL_CHARS)), MAX_TOOL_CHARS)
    return ToolOutput(text=page(text, int(args.get("offset", 0)), max_chars))


def register(registry: McpRegistry) -> None:
    registry.add_tool(
        ToolSpec(
            name="bay_docs_search",
            title="Search the Bay docs",
            description=(
                "Search Bay's skill, docs, glossary and alert registry. Returns ranked "
                "sections with a slug to pass to bay_docs_read. An empty query lists all "
                "documents, schemas and recipes."
            ),
            input_schema=_SEARCH_SCHEMA,
            handler=_search,
            min_mode="knowledge",
            annotations=READ_ONLY_ANNOTATIONS,
            scrub_exempt=True,
        )
    )
    registry.add_tool(
        ToolSpec(
            name="bay_docs_read",
            title="Read a Bay doc",
            description=(
                'Read Bay documentation as plain text. Start with slug="skill". Long '
                "documents come in pages; read on with offset."
            ),
            input_schema=_READ_SCHEMA,
            handler=_read,
            min_mode="knowledge",
            annotations=READ_ONLY_ANNOTATIONS,
            scrub_exempt=True,
        )
    )
