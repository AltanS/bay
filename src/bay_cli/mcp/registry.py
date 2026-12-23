"""Typed specs for everything the server offers, and the mode gate in front of them.

A feature module adds its specs in one function::

    def register(registry: McpRegistry) -> None:
        registry.add_tool(ToolSpec(name="bay_status", ..., handler=_status))

Every spec has a ``min_mode``. The lists hide what the server's mode does not reach, and
a direct call to a hidden tool fails with ``MUTATION_DISABLED``.
"""
from __future__ import annotations

import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.parse import unquote

from bay_cli.mcp.config import McpConfig, McpMode, mode_allows
from bay_cli.mcp.protocol import (
    CANCELLED,
    ERR_INVALID_PARAMS,
    ERR_RESOURCE_NOT_FOUND,
    MAX_RESOURCE_CHARS,
    MAX_TOOL_CHARS,
    MUTATION_DISABLED,
    JsonRpcError,
    McpToolError,
)
from bay_cli.mcp.scrub import SecretScrubber

_TOOL_NAME_RE: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")

#: Reads only. It may write local caches, but changes no fleet file and no box.
READ_ONLY_ANNOTATIONS: Final[Mapping[str, bool]] = {
    "readOnlyHint": True,
    "destructiveHint": False,
}
#: Changes a box or a fleet.
MUTATING_ANNOTATIONS: Final[Mapping[str, bool]] = {
    "readOnlyHint": False,
    "destructiveHint": True,
}


@dataclass(frozen=True)
class ToolContext:
    """What a tool handler gets besides its arguments."""

    config: McpConfig
    scrubber: SecretScrubber = field(default_factory=SecretScrubber)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    send_progress: Callable[[float, float | None, str | None], None] = lambda *_: None
    send_log: Callable[[str, Any], None] = lambda *_: None

    def progress(
        self, progress: float, total: float | None = None, message: str | None = None
    ) -> None:
        """Report progress. Does nothing when the client did not ask, or after the call."""
        self.send_progress(progress, total, message)

    def log(self, level: str, data: Any) -> None:
        """Send a log message to the client, scrubbed, when its log level allows it."""
        self.send_log(level, data)

    def raise_if_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise McpToolError(CANCELLED, "the call was cancelled")


@dataclass(frozen=True)
class ToolOutput:
    """The result of a tool. ``text`` alone sends plain text and no structured content."""

    payload: Mapping[str, Any] | None = None
    text: str | None = None
    is_error: bool = False


#: A plain mapping is a payload; it counts as an error when its ``ok`` is false.
ToolHandler = Callable[[Mapping[str, Any], ToolContext], ToolOutput | Mapping[str, Any]]
ResourceReader = Callable[[McpConfig], str]
#: The first argument holds the values of the ``{placeholders}`` in the URI.
TemplateReader = Callable[[Mapping[str, str], McpConfig], str]
PromptRenderer = Callable[[Mapping[str, str]], str]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: Mapping[str, Any]
    handler: ToolHandler
    min_mode: McpMode
    annotations: Mapping[str, bool] = field(default_factory=lambda: READ_ONLY_ANNOTATIONS)
    title: str | None = None
    #: Only for static Bay docs: the scrubber would mangle their example keys.
    scrub_exempt: bool = False
    max_chars: int = MAX_TOOL_CHARS

    def definition(self) -> dict[str, Any]:
        wire: dict[str, Any] = {"name": self.name}
        if self.title:
            wire["title"] = self.title
        wire["description"] = self.description
        wire["inputSchema"] = dict(self.input_schema)
        wire["annotations"] = dict(self.annotations)
        return wire


@dataclass(frozen=True)
class ResourceSpec:
    uri: str
    name: str
    description: str
    read: ResourceReader
    mime_type: str = "text/markdown"
    min_mode: McpMode = "knowledge"
    scrub_exempt: bool = False
    max_chars: int = MAX_RESOURCE_CHARS

    def definition(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "name": self.name,
            "description": self.description,
            "mimeType": self.mime_type,
        }


@dataclass(frozen=True)
class ResourceTemplateSpec:
    """A family of resources. ``{name}`` matches one path segment, ``{+name}`` several."""

    uri_template: str
    name: str
    description: str
    read: TemplateReader
    mime_type: str = "text/markdown"
    min_mode: McpMode = "knowledge"
    scrub_exempt: bool = False
    max_chars: int = MAX_RESOURCE_CHARS

    def definition(self) -> dict[str, Any]:
        return {
            "uriTemplate": self.uri_template,
            "name": self.name,
            "description": self.description,
            "mimeType": self.mime_type,
        }

    def match(self, uri: str) -> dict[str, str] | None:
        """The placeholder values when ``uri`` fits, without any path traversal."""
        pattern = ""
        for part in re.split(r"(\{\+?\w+\})", self.uri_template):
            if part.startswith("{"):
                name = part.strip("{+}")
                pattern += f"(?P<{name}>{'.+' if part[1] == '+' else '[^/]+'})"
            else:
                pattern += re.escape(part)
        found = re.fullmatch(pattern, uri)
        if found is None:
            return None
        values = {name: unquote(value) for name, value in found.groupdict().items()}
        for value in values.values():
            if value.startswith("/") or "\\" in value or not value.isprintable():
                return None
            if not {".", "..", ""}.isdisjoint(value.split("/")):
                return None
        return values


@dataclass(frozen=True)
class PromptArgument:
    name: str
    description: str
    required: bool = False


@dataclass(frozen=True)
class PromptSpec:
    name: str
    description: str
    render: PromptRenderer
    arguments: tuple[PromptArgument, ...] = ()
    title: str | None = None
    min_mode: McpMode = "knowledge"
    scrub_exempt: bool = False

    def definition(self) -> dict[str, Any]:
        wire: dict[str, Any] = {"name": self.name}
        if self.title:
            wire["title"] = self.title
        wire["description"] = self.description
        wire["arguments"] = [
            {"name": a.name, "description": a.description, "required": a.required}
            for a in self.arguments
        ]
        return wire


@dataclass(frozen=True)
class SkillSpec:
    """An entry of the MCP Skills extension.

    ``uri`` is the ``SKILL.md`` resource and ``files`` are the URIs of the skill's other
    files. All of them must be registered resources, because clients fetch them with
    ``resources/read`` and check the digest.
    """

    name: str
    uri: str
    files: tuple[str, ...] = ()
    min_mode: McpMode = "knowledge"


class McpRegistry:
    """Everything the server can offer. Built once, then read by many threads."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._resources: dict[str, ResourceSpec] = {}
        self._templates: dict[str, ResourceTemplateSpec] = {}
        self._prompts: dict[str, PromptSpec] = {}
        self._skills: dict[str, SkillSpec] = {}

    # ── adding ──────────────────────────────────────────────────────────────

    def add_tool(self, spec: ToolSpec) -> None:
        if not _TOOL_NAME_RE.fullmatch(spec.name):
            raise ValueError(f"invalid tool name {spec.name!r}")
        if spec.min_mode != "deploy" and spec.annotations.get("readOnlyHint") is not True:
            raise ValueError(f"tool {spec.name!r} is not read-only, so it needs min_mode='deploy'")
        self._add(self._tools, spec.name, spec)

    def add_resource(self, spec: ResourceSpec) -> None:
        self._add(self._resources, spec.uri, spec)

    def add_resource_template(self, spec: ResourceTemplateSpec) -> None:
        self._add(self._templates, spec.uri_template, spec)

    def add_prompt(self, spec: PromptSpec) -> None:
        self._add(self._prompts, spec.name, spec)

    def add_skill(self, spec: SkillSpec) -> None:
        self._add(self._skills, spec.uri, spec)

    @staticmethod
    def _add[T](table: dict[str, T], key: str, spec: T) -> None:
        if key in table:
            raise ValueError(f"{key!r} is registered twice")
        table[key] = spec

    def has_resource(self, uri: str) -> bool:
        return uri in self._resources

    def has_skill(self, uri: str) -> bool:
        return uri in self._skills

    # ── reading, gated by mode ──────────────────────────────────────────────

    def list_tools(self, mode: McpMode) -> list[ToolSpec]:
        return [t for t in self._tools.values() if mode_allows(mode, t.min_mode)]

    def get_tool(self, name: str, mode: McpMode) -> ToolSpec:
        """The tool, or an error that says whether it is unknown or switched off."""
        spec = self._tools.get(name)
        if spec is None:
            raise JsonRpcError(ERR_INVALID_PARAMS, f"Unknown tool: {name[:80]}")
        if not mode_allows(mode, spec.min_mode):
            raise McpToolError(
                MUTATION_DISABLED,
                f"{name} needs `bay mcp --mode {spec.min_mode}`; this server runs in {mode} mode",
                hint="Only the operator can restart the server in another mode. "
                "Give the operator the `bay` command instead.",
                data={"required_mode": spec.min_mode, "mode": mode},
            )
        return spec

    def list_resources(self, mode: McpMode) -> list[ResourceSpec]:
        return [r for r in self._resources.values() if mode_allows(mode, r.min_mode)]

    def list_resource_templates(self, mode: McpMode) -> list[ResourceTemplateSpec]:
        return [t for t in self._templates.values() if mode_allows(mode, t.min_mode)]

    def find_resource(
        self, uri: str, mode: McpMode
    ) -> tuple[ResourceSpec | ResourceTemplateSpec, ResourceReader]:
        """The spec behind ``uri`` and a reader for it. A hidden resource is not found."""
        exact = self._resources.get(uri)
        if exact is not None and mode_allows(mode, exact.min_mode):
            return exact, exact.read
        for template in self.list_resource_templates(mode):
            values = template.match(uri)
            if values is not None:
                return template, _bind(template.read, values)
        raise JsonRpcError(
            ERR_RESOURCE_NOT_FOUND, f"Resource not found: {uri[:200]}", data={"uri": uri[:200]}
        )

    def list_prompts(self, mode: McpMode) -> list[PromptSpec]:
        return [p for p in self._prompts.values() if mode_allows(mode, p.min_mode)]

    def get_prompt(self, name: str, mode: McpMode) -> PromptSpec:
        spec = self._prompts.get(name)
        if spec is None or not mode_allows(mode, spec.min_mode):
            raise JsonRpcError(ERR_INVALID_PARAMS, f"Unknown prompt: {name[:80]}")
        return spec

    def list_skills(self, mode: McpMode) -> list[SkillSpec]:
        return [s for s in self._skills.values() if mode_allows(mode, s.min_mode)]

    def get_skill(self, uri: str, mode: McpMode) -> SkillSpec:
        spec = self._skills.get(uri)
        if spec is None or not mode_allows(mode, spec.min_mode):
            raise JsonRpcError(ERR_INVALID_PARAMS, f"Unknown skill: {uri[:200]}")
        return spec

    # ── docs ────────────────────────────────────────────────────────────────

    def public_tool_definitions(self) -> list[dict[str, Any]]:
        """Every tool in every mode, with its ``minMode``, for the generated reference."""
        return [{**t.definition(), "minMode": t.min_mode} for t in self._tools.values()]


def _bind(read: TemplateReader, values: Mapping[str, str]) -> ResourceReader:
    return lambda config: read(values, config)
