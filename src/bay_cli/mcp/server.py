"""The ``bay mcp`` server: MCP method dispatch, concurrency, and the entry points.

One thread reads requests, the calling thread answers the cheap ones, and a small pool
runs tools and file reads. A slow tool therefore never delays ``ping`` or a cancel.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.util
import json
import logging
import queue
import signal
import sys
import threading
import traceback
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Any, BinaryIO, Final, TextIO

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from bay_cli.context import package_root
from bay_cli.mcp.config import DEFAULT_MODE, McpConfig, McpMode
from bay_cli.mcp.protocol import (
    ERR_INTERNAL,
    ERR_INVALID_PARAMS,
    ERR_INVALID_REQUEST,
    ERR_METHOD_NOT_FOUND,
    ERR_PARSE,
    ERR_RESOURCE_NOT_FOUND,
    ERR_SERVER_BUSY,
    INTERNAL_ERROR,
    MCP_SERVER_NAME,
    NOT_FOUND,
    SKILLS_EXTENSION,
    VALIDATION_ERROR,
    JsonRpcError,
    McpToolError,
    build_initialize_instructions,
    cap_text,
    jsonrpc_error,
    jsonrpc_result,
    negotiate_protocol_version,
    server_version,
    to_jsonable,
    tool_result,
)
from bay_cli.mcp.registry import (
    MUTATING_ANNOTATIONS,
    McpRegistry,
    ResourceSpec,
    SkillSpec,
    ToolContext,
    ToolOutput,
    ToolSpec,
)
from bay_cli.mcp.scrub import SecretScrubber
from bay_cli.mcp.transport import Incoming, StdioTransport

_LOG = logging.getLogger(__name__)

LOG_LEVELS: Final = (
    "debug",
    "info",
    "notice",
    "warning",
    "error",
    "critical",
    "alert",
    "emergency",
)
MAX_WORKERS: Final = 4
#: Running and waiting calls together. More than that is a client bug.
MAX_ACTIVE_REQUESTS: Final = 64
#: After stdin closes, running calls get this long to finish, and again to stop.
SHUTDOWN_GRACE_SECONDS: Final = 5.0

#: Methods that read files or run a tool, so they go to the worker pool.
_POOLED_METHODS: Final = frozenset(
    {"tools/call", "resources/read", "prompts/get", "skills/list", "skills/get"}
)

#: Tools that a read-only session can only use on harmless targets. In deploy mode the same
#: call can stop a deploy, so there the client must treat it as one that changes things.
_CHANGES_IN_DEPLOY_MODE: Final = frozenset({"bay_op_cancel"})

SKILL_RESOURCE_URI: Final = "bay://skill"
SKILL_URI: Final = "skill://bay/SKILL.md"

#: Modules of this package that add specs through ``register(registry)``. One that is
#: not in the checkout yet is skipped, so each can land by itself; one that is there and
#: fails to import stops the server.
_FEATURE_MODULES: Final = (
    "resources",
    "prompts",
    "tools_knowledge",
    "tools_read",
    "tools_ops",
    "tools_deploy",
)


def _read_skill(_config: McpConfig) -> str:
    try:
        return (package_root() / "SKILL.md").read_text(encoding="utf-8")
    except OSError as exc:
        raise McpToolError(
            NOT_FOUND, "SKILL.md is missing from the checkout", hint="Run `bay self update`."
        ) from exc


def _register_skill(registry: McpRegistry) -> None:
    """``SKILL.md`` as a resource and as a skill, unless a feature module serves them."""
    for uri in (SKILL_RESOURCE_URI, SKILL_URI):
        if not registry.has_resource(uri):
            registry.add_resource(
                ResourceSpec(
                    uri=uri,
                    name="bay",
                    description="How to operate Bay: rules, commands, and a map of the docs.",
                    read=_read_skill,
                    scrub_exempt=True,
                )
            )
    if not registry.has_skill(SKILL_URI):
        registry.add_skill(SkillSpec(name="bay", uri=SKILL_URI))


def build_registry() -> McpRegistry:
    """Every spec of every mode. The mode decides later what a client sees."""
    registry = McpRegistry()
    for name in _FEATURE_MODULES:
        module_name = f"{__package__}.{name}"
        if importlib.util.find_spec(module_name) is not None:
            importlib.import_module(module_name).register(registry)
    _register_skill(registry)
    return registry


def parse_frontmatter(text: str) -> dict[str, Any]:
    """The YAML block at the top of a ``SKILL.md`` as JSON data. Empty when there is none."""
    head, _, rest = text.partition("---\n")
    block, end, _ = rest.partition("\n---\n")
    if head or not end:
        return {}
    try:
        data = YAML(typ="safe", pure=True).load(block)
    except YAMLError:
        return {}
    return to_jsonable(data) if isinstance(data, dict) else {}


@contextlib.contextmanager
def _sigterm_as_ctrl_c() -> Iterator[None]:
    """Make SIGTERM raise ``KeyboardInterrupt``, so that the cleanup runs for it too.

    A client sends SIGTERM when closing stdin did not end the server soon enough. Python
    sets signal handlers in the main thread only; elsewhere this does nothing.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)


@dataclass
class _Call:
    """One request that may be running in the pool."""

    request_id: str | int
    context: ToolContext
    finished: threading.Event
    future: Future[None] | None = None


class BayMcpServer:
    """MCP over JSON-RPC 2.0. ``handle_message`` is synchronous; ``serve`` runs the loop."""

    def __init__(
        self,
        config: McpConfig | None = None,
        *,
        registry: McpRegistry | None = None,
        max_workers: int = MAX_WORKERS,
        shutdown_grace_seconds: float = SHUTDOWN_GRACE_SECONDS,
    ) -> None:
        self.config = config or McpConfig()
        self.registry = registry if registry is not None else build_registry()
        self.scrubber = SecretScrubber(self.config.extra_secrets)
        self._max_workers = max_workers
        self._grace = shutdown_grace_seconds
        self._log_level = LOG_LEVELS.index("warning")
        self._transport: StdioTransport | None = None
        self._lock = threading.Lock()
        self._active: dict[str, _Call] = {}
        self._validators: dict[str, Any] = {}
        self._methods: dict[str, Callable[[Mapping[str, Any], ToolContext], Mapping[str, Any]]] = {
            "initialize": self._initialize,
            "ping": lambda _params, _context: {},
            "logging/setLevel": self._set_level,
            "tools/list": self._list_tools,
            "tools/call": self._call_tool,
            "resources/list": self._list_resources,
            "resources/templates/list": self._list_resource_templates,
            "resources/read": self._read_resource,
            "prompts/list": self._list_prompts,
            "prompts/get": self._get_prompt,
            "skills/list": self._list_skills,
            "skills/get": self._get_skill,
        }

    @property
    def mode(self) -> McpMode:
        return self.config.mode

    # ── one message ─────────────────────────────────────────────────────────

    def handle_message(self, message: Any) -> dict[str, Any] | None:
        """Answer one parsed message in this thread. None for a notification."""
        refusal = self._refusal(message)
        if refusal is not None:
            return refusal
        if "id" not in message:
            if "method" in message:
                self._handle_notification(message)
            return None
        if "method" not in message:
            return None  # a reply; this server sends no requests
        call = self._new_call(message)
        try:
            return self._answer(message, call)
        finally:
            call.finished.set()

    @staticmethod
    def _refusal(message: Any) -> dict[str, Any] | None:
        """The error for a message that is not valid JSON-RPC, else None."""
        if isinstance(message, list):
            text = "JSON-RPC batch arrays are not supported"
            return jsonrpc_error(None, ERR_INVALID_REQUEST, text)
        if not isinstance(message, Mapping):
            return jsonrpc_error(None, ERR_INVALID_REQUEST, "a message must be a JSON object")
        request_id = _request_id(message)
        if "id" in message and request_id is None:
            return jsonrpc_error(None, ERR_INVALID_REQUEST, "id must be a string or an integer")
        if message.get("jsonrpc") != "2.0":
            return jsonrpc_error(request_id, ERR_INVALID_REQUEST, "jsonrpc must be '2.0'")
        if "method" in message:
            if not isinstance(message["method"], str):
                return jsonrpc_error(request_id, ERR_INVALID_REQUEST, "method must be a string")
        elif "result" not in message and "error" not in message:
            return jsonrpc_error(request_id, ERR_INVALID_REQUEST, "missing method")
        return None

    def _answer(self, message: Mapping[str, Any], call: _Call) -> dict[str, Any]:
        """Run a request. Every failure becomes a reply, and no reply holds a raw secret."""
        try:
            params = message.get("params")
            if params is None:
                params = {}
            if not isinstance(params, Mapping):
                raise JsonRpcError(ERR_INVALID_PARAMS, "params must be an object")
            method = self._methods.get(message["method"])
            if method is None:
                raise JsonRpcError(
                    ERR_METHOD_NOT_FOUND, f"unknown method {message['method'][:80]!r}"
                )
            return jsonrpc_result(call.request_id, method(params, call.context))
        except JsonRpcError as exc:
            data = self.scrubber.scrub_payload(exc.data)
            text = self.scrubber.scrub_text(str(exc))
            return jsonrpc_error(call.request_id, exc.code, text, data=data)
        except Exception as exc:  # noqa: BLE001 - one bad request must not stop the server
            self._log_failure()
            text = self.scrubber.scrub_text(f"{type(exc).__name__}: {exc}")
            return jsonrpc_error(call.request_id, ERR_INTERNAL, cap_text(text, 1000).text)

    def _log_failure(self) -> None:
        """The traceback of the current exception, scrubbed, for the server's own log."""
        try:
            text = self.scrubber.scrub_text(traceback.format_exc())
        except Exception:  # noqa: BLE001 - this runs where nothing may raise any more
            text = "[traceback dropped: the scrubber failed]"
        _LOG.info("%s", text)

    def _handle_notification(self, message: Mapping[str, Any]) -> None:
        if message["method"] != "notifications/cancelled":
            return  # `notifications/initialized` and unknown ones need no action
        params = message.get("params")
        target = params.get("requestId") if isinstance(params, Mapping) else None
        with self._lock:
            call = self._active.get(json.dumps(target)) if isinstance(target, str | int) else None
            if call is None:
                return
            call.context.cancel_event.set()
            if call.future is not None and call.future.cancel():
                self._active.pop(json.dumps(target), None)

    # ── progress and log notifications ──────────────────────────────────────

    def _new_call(self, message: Mapping[str, Any]) -> _Call:
        params = message.get("params")
        meta = params.get("_meta") if isinstance(params, Mapping) else None
        token = meta.get("progressToken") if isinstance(meta, Mapping) else None
        finished = threading.Event()
        last = float("-inf")

        def send_progress(progress: float, total: float | None, text: str | None) -> None:
            nonlocal last
            if token is None or finished.is_set() or progress <= last:
                return
            last = progress
            update: dict[str, Any] = {"progressToken": token, "progress": progress}
            if total is not None:
                update["total"] = total
            if text:
                update["message"] = self.scrubber.scrub_text(text)
            self._notify("notifications/progress", update)

        return _Call(
            request_id=message["id"],
            finished=finished,
            context=ToolContext(
                config=self.config,
                scrubber=self.scrubber,
                send_progress=send_progress,
                send_log=self.log,
            ),
        )

    def log(self, level: str, data: Any) -> None:
        """Send ``notifications/message`` when ``level`` reaches the client's threshold."""
        if LOG_LEVELS.index(level) >= self._log_level:
            clean = self.scrubber.scrub_payload(to_jsonable(data))
            self._notify(
                "notifications/message", {"level": level, "logger": MCP_SERVER_NAME, "data": clean}
            )

    def _notify(self, method: str, params: Mapping[str, Any]) -> None:
        if self._transport is not None:
            self._transport.send_notification(method, params)

    # ── methods ─────────────────────────────────────────────────────────────

    def _initialize(self, params: Mapping[str, Any], _context: ToolContext) -> dict[str, Any]:
        return {
            "protocolVersion": negotiate_protocol_version(params.get("protocolVersion")),
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
                "prompts": {"listChanged": False},
                "logging": {},
                "extensions": {SKILLS_EXTENSION: {}},
            },
            "serverInfo": {
                "name": MCP_SERVER_NAME,
                "title": "Bay",
                "version": server_version(),
            },
            "instructions": build_initialize_instructions(
                self.mode, self.config.startup_fleet_name
            ),
        }

    def _set_level(self, params: Mapping[str, Any], _context: ToolContext) -> dict[str, Any]:
        level = params.get("level")
        if level not in LOG_LEVELS:
            raise JsonRpcError(ERR_INVALID_PARAMS, f"level must be one of {', '.join(LOG_LEVELS)}")
        self._log_level = LOG_LEVELS.index(level)
        return {}

    def _list_tools(self, _params: Mapping[str, Any], _context: ToolContext) -> dict[str, Any]:
        return {"tools": [self._tool_definition(t) for t in self.registry.list_tools(self.mode)]}

    def _tool_definition(self, spec: ToolSpec) -> dict[str, Any]:
        definition = spec.definition()
        if self.mode == "deploy" and spec.name in _CHANGES_IN_DEPLOY_MODE:
            definition["annotations"] = dict(MUTATING_ANNOTATIONS)
        return definition

    def _call_tool(self, params: Mapping[str, Any], context: ToolContext) -> dict[str, Any]:
        name = _required_str(params, "name")
        args = params.get("arguments")
        args = {} if args is None else args
        if not isinstance(args, Mapping):
            raise JsonRpcError(ERR_INVALID_PARAMS, "arguments must be an object")
        spec: ToolSpec | None = None
        try:
            spec = self.registry.get_tool(name, self.mode)
            self._validate_arguments(spec, args)
            output = spec.handler(args, context)
            return self._render(spec, output)
        except JsonRpcError:
            raise
        except McpToolError as exc:
            payload = exc.payload()
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - the model gets the reason
            self._log_failure()
            payload = McpToolError(INTERNAL_ERROR, f"{type(exc).__name__}: {exc}").payload()
        clean = self.scrubber.scrub_payload(to_jsonable(payload))
        return tool_result(clean, is_error=True)

    def _validate_arguments(self, spec: ToolSpec, args: Mapping[str, Any]) -> None:
        import jsonschema  # slow to import, and `initialize` should not wait for it

        validator = self._validators.get(spec.name)
        if validator is None:
            validator = jsonschema.Draft202012Validator(dict(spec.input_schema))
            self._validators[spec.name] = validator
        problem = jsonschema.exceptions.best_match(validator.iter_errors(dict(args)))
        if problem is not None:
            where = ".".join(str(part) for part in problem.absolute_path) or "arguments"
            raise McpToolError(
                VALIDATION_ERROR,
                cap_text(f"{where}: {problem.message}", 500).text,
                hint=f"Read the inputSchema of {spec.name}.",
                data={"field": where},
            )

    def _render(self, spec: ToolSpec, output: ToolOutput | Mapping[str, Any]) -> dict[str, Any]:
        """Scrub first, then cut: a secret that is cut in half no longer looks like one."""
        if not isinstance(output, ToolOutput):
            output = ToolOutput(payload=output, is_error=output.get("ok") is False)
        payload = None if output.payload is None else to_jsonable(output.payload)
        text = output.text
        if not spec.scrub_exempt:
            payload = self.scrubber.scrub_payload(payload)
            text = None if text is None else self.scrubber.scrub_text(text)
        return tool_result(
            payload, text=text, is_error=output.is_error, max_chars=spec.max_chars
        )

    def _list_resources(self, _params: Mapping[str, Any], _context: ToolContext) -> dict[str, Any]:
        return {"resources": [r.definition() for r in self.registry.list_resources(self.mode)]}

    def _list_resource_templates(
        self, _params: Mapping[str, Any], _context: ToolContext
    ) -> dict[str, Any]:
        templates = self.registry.list_resource_templates(self.mode)
        return {"resourceTemplates": [t.definition() for t in templates]}

    def _resource_text(self, uri: str) -> tuple[str, str, int]:
        """Text (scrubbed unless exempt), MIME type and size cap of a resource."""
        spec, read = self.registry.find_resource(uri, self.mode)
        try:
            text = read(self.config)
        except McpToolError as exc:
            code = ERR_RESOURCE_NOT_FOUND if exc.code == NOT_FOUND else ERR_INTERNAL
            raise JsonRpcError(code, str(exc), data=exc.payload()["error"]) from exc
        clean = text if spec.scrub_exempt else self.scrubber.scrub_text(text)
        return clean, spec.mime_type, spec.max_chars

    def _read_resource(self, params: Mapping[str, Any], _context: ToolContext) -> dict[str, Any]:
        uri = _required_str(params, "uri")
        text, mime_type, max_chars = self._resource_text(uri)
        capped = cap_text(text, max_chars)
        content: dict[str, Any] = {"uri": uri, "mimeType": mime_type, "text": capped.text}
        if capped.truncated:
            content["_meta"] = {"truncated": True, "truncation": capped.metadata()}
        return {"contents": [content]}

    def _list_prompts(self, _params: Mapping[str, Any], _context: ToolContext) -> dict[str, Any]:
        return {"prompts": [p.definition() for p in self.registry.list_prompts(self.mode)]}

    def _get_prompt(self, params: Mapping[str, Any], _context: ToolContext) -> dict[str, Any]:
        spec = self.registry.get_prompt(_required_str(params, "name"), self.mode)
        raw = params.get("arguments")
        raw = {} if raw is None else raw
        if not isinstance(raw, Mapping) or not all(isinstance(v, str) for v in raw.values()):
            raise JsonRpcError(ERR_INVALID_PARAMS, "arguments must map names to strings")
        missing = [a.name for a in spec.arguments if a.required and not raw.get(a.name)]
        if missing:
            raise JsonRpcError(ERR_INVALID_PARAMS, f"missing arguments: {', '.join(missing)}")
        known = {a.name for a in spec.arguments}
        text = spec.render({name: value for name, value in raw.items() if name in known})
        if not spec.scrub_exempt:
            text = self.scrubber.scrub_text(text)
        content = {"type": "text", "text": cap_text(text).text}
        return {
            "description": spec.description,
            "messages": [{"role": "user", "content": content}],
        }

    def _skill_entry(self, spec: SkillSpec) -> dict[str, Any]:
        files = []
        frontmatter: dict[str, Any] = {}
        for uri in (spec.uri, *spec.files):
            text, _, _ = self._resource_text(uri)
            if uri == spec.uri:
                frontmatter = parse_frontmatter(text)
            data = text.encode("utf-8")
            digest = f"sha256:{hashlib.sha256(data).hexdigest()}"
            files.append({"uri": uri, "digest": digest, "size": len(data)})
        return {
            "uri": spec.uri,
            "frontmatter": {"name": spec.name, **frontmatter},
            "resources": files,
        }

    def _list_skills(self, _params: Mapping[str, Any], _context: ToolContext) -> dict[str, Any]:
        entries = [self._skill_entry(s) for s in self.registry.list_skills(self.mode)]
        return {"resultType": "complete", "skills": entries}

    def _get_skill(self, params: Mapping[str, Any], _context: ToolContext) -> dict[str, Any]:
        spec = self.registry.get_skill(_required_str(params, "uri"), self.mode)
        return {"resultType": "complete", "skill": self._skill_entry(spec)}

    # ── the loop ────────────────────────────────────────────────────────────

    def serve(
        self,
        stdin: BinaryIO | TextIO | None = None,
        stdout: BinaryIO | TextIO | None = None,
    ) -> bool:
        """Serve until stdin closes. Ctrl-C and SIGTERM raise ``KeyboardInterrupt``.

        False when a call was still running after the shutdown grace period. Its thread
        lives on, so the caller must end the process itself.
        """
        transport = StdioTransport(stdin or sys.stdin.buffer, stdout or sys.stdout.buffer)
        self._transport = transport
        inbox: queue.Queue[Incoming | None] = queue.Queue(maxsize=MAX_ACTIVE_REQUESTS)

        def read() -> None:
            try:
                for item in transport.incoming():
                    inbox.put(item)
            finally:
                inbox.put(None)

        threading.Thread(target=read, name="bay-mcp-reader", daemon=True).start()
        pool = ThreadPoolExecutor(self._max_workers, thread_name_prefix="bay-mcp-tool")
        grace = self._grace
        with _sigterm_as_ctrl_c():
            try:
                while not transport.closed and (item := inbox.get()) is not None:
                    try:
                        self._accept(item, transport, pool)
                    except Exception:  # noqa: BLE001 - one message must not end the session
                        self._log_failure()
                        transport.send(_internal_error(_request_id(item.payload)))
            except KeyboardInterrupt:
                grace = 0.0
                raise
            finally:
                try:
                    idle = self._stop_calls(grace)
                    pool.shutdown(wait=idle, cancel_futures=True)
                finally:  # also when a second signal cuts the grace period short
                    self._transport = None
                    self._stop_operations()
        return idle

    def _accept(self, item: Incoming, transport: StdioTransport, pool: ThreadPoolExecutor) -> None:
        if item.error is not None:
            transport.send(jsonrpc_error(None, ERR_PARSE, item.error))
            return
        message = item.payload
        # The refusal comes first: it makes sure that `method` is a string.
        pooled = (
            self._refusal(message) is None
            and "id" in message
            and message.get("method") in _POOLED_METHODS
        )
        if not pooled:
            reply = self.handle_message(message)
            if reply is not None:
                transport.send(reply)
            return

        call = self._new_call(message)
        key = json.dumps(call.request_id)
        with self._lock:
            if key in self._active:
                refusal = (ERR_INVALID_REQUEST, "a request with this id is still running")
            elif len(self._active) >= MAX_ACTIVE_REQUESTS:
                refusal = (ERR_SERVER_BUSY, "too many requests at once; try again later")
            else:
                call.future = pool.submit(self._run_call, key, message, call, transport)
                self._active[key] = call
                return
        transport.send(jsonrpc_error(call.request_id, *refusal))

    def _run_call(
        self, key: str, message: Mapping[str, Any], call: _Call, transport: StdioTransport
    ) -> None:
        try:
            reply = self._answer(message, call)
        except Exception:  # noqa: BLE001 - without a reply the client would wait for ever
            self._log_failure()
            reply = _internal_error(call.request_id)
        finally:
            call.finished.set()
            with self._lock:
                self._active.pop(key, None)
        # The client dropped a cancelled request, and MCP asks for no reply to it.
        if not call.context.cancel_event.is_set():
            transport.send(reply)

    def _stop_operations(self) -> None:
        """Stop the read-only operations this process started. A change to a box goes on.

        After Ctrl-C the caller ends the process with ``os._exit``, which skips the exit
        hook of ``operations``. That hook must not run as well after a normal end: a
        second SIGTERM makes a runner send SIGKILL. So the manager is taken away first.
        """
        from bay_cli.mcp import operations  # it imports the registry, as this module does

        manager = operations._manager
        if manager is None:
            return
        operations.set_operation_manager(None)
        try:
            manager.on_server_shutdown()
        except Exception:  # noqa: BLE001 - the server ends in any case
            self._log_failure()

    def _stop_calls(self, grace: float) -> bool:
        """Let running calls finish, then cancel them. True when none is left."""
        with self._lock:
            calls = list(self._active.values())
        futures = [call.future for call in calls if call.future is not None]
        if wait(futures, timeout=grace).not_done:
            for call in calls:
                call.context.cancel_event.set()
        return not wait(futures, timeout=grace).not_done


def _request_id(message: Any) -> str | int | None:
    """The id to answer ``message`` with. None when it has no usable one."""
    value = message.get("id") if isinstance(message, Mapping) else None
    return value if isinstance(value, str | int) and not isinstance(value, bool) else None


def _internal_error(request_id: str | int | None) -> dict[str, Any]:
    """Without the reason: this is for the case that scrubbing the reason failed as well."""
    return jsonrpc_error(request_id, ERR_INTERNAL, "internal error")


def _required_str(params: Mapping[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise JsonRpcError(ERR_INVALID_PARAMS, f"{key} must be a non-empty string")
    return value


def serve_mcp_stdio(
    config: McpConfig | None = None,
    *,
    stdin: BinaryIO | TextIO | None = None,
    stdout: BinaryIO | TextIO | None = None,
) -> bool:
    """Run the server with the full registry. See :meth:`BayMcpServer.serve`."""
    return BayMcpServer(config).serve(stdin=stdin, stdout=stdout)


# ── client configuration ────────────────────────────────────────────────────


@dataclass(frozen=True)
class ClientFormat:
    """Where a client keeps its MCP servers, and in which shape."""

    label: str
    path: str
    shape: str = "mcpServers"
    note: str = ""


CLIENT_FORMATS: Final[Mapping[str, ClientFormat]] = {
    "claude": ClientFormat("Claude Code", ".mcp.json in the project, or ~/.claude.json", "typed"),
    "codex": ClientFormat("Codex", "~/.codex/config.toml", "toml"),
    "cursor": ClientFormat("Cursor", "~/.cursor/mcp.json", "typed"),
    "gemini": ClientFormat("Gemini CLI", "~/.gemini/settings.json"),
    "opencode": ClientFormat(
        "OpenCode",
        "~/.config/opencode/opencode.json",
        "opencode",
        "OpenCode 1.x takes the `bay` entry directly under `mcp`, without `servers`.",
    ),
    "pi": ClientFormat("Pi", "~/.pi/agent/mcp.json"),
    "windsurf": ClientFormat("Windsurf", "~/.codeium/windsurf/mcp_config.json"),
    "generic": ClientFormat("any other MCP client", "the MCP server settings of the client"),
}


def render_client_config(
    harness: str, *, fleet: str | None = None, mode: McpMode = DEFAULT_MODE
) -> str:
    """The snippet that registers ``bay mcp`` in one client. Raises ``ValueError``."""
    client = CLIENT_FORMATS.get(harness)
    if client is None:
        raise ValueError(f"unknown client {harness!r}, expected one of {', '.join(CLIENT_FORMATS)}")
    args = ["mcp", *(["--fleet", fleet] if fleet else []), "--mode", mode]
    if client.shape == "toml":
        # A JSON string is a valid TOML basic string.
        quoted = ", ".join(json.dumps(arg) for arg in args)
        return f'[mcp_servers.bay]\ncommand = "bay"\nargs = [{quoted}]\n'
    config: dict[str, Any]
    if client.shape == "opencode":
        config = {"mcp": {"servers": {"bay": {"type": "local", "command": ["bay", *args]}}}}
    else:
        server: dict[str, Any] = {"type": "stdio"} if client.shape == "typed" else {}
        config = {"mcpServers": {"bay": {**server, "command": "bay", "args": args}}}
    return json.dumps(config, indent=2) + "\n"
