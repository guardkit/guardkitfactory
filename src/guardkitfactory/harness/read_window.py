"""``read_file``'s default window, kept at the released 100 lines.

Deep Agents 0.7.44 raised ``read_file``'s default from 100 to 1,000 lines (upstream
#8081). The factory measures a library upgrade alone, so every role keeps the window
it had: 100 lines when a call names no ``limit``. The 1,000-line window is a later,
separately measured change (set ``READ_WINDOW_LINES`` to 1000, or stop registering
the profile).

The library offers no single setting for the window. This uses the supported
pieces, the same way the library's own Nemotron harness profile sets its window
(500 lines):

* :class:`ReadWindowMiddleware` shows the model ``read_file`` as the released
  library did (the description says "up to 100 lines", the ``limit`` default in
  its schema is 100) and gives a call that names no ``limit`` 100 lines.
* :func:`register_read_window_profile` adds it to every agent built for an
  ``openai``-provider model (the harness only builds those: local Chat Completions
  through the gateway) through ``deepagents.register_harness_profile``. A profile's
  ``extra_middleware`` reaches the main agent, its general-purpose helper and
  declarative helpers.
* :func:`with_read_window` gives the same window to ``read_file`` tools a caller
  builds itself (the planner builds its own file tools).
"""

from __future__ import annotations

import inspect
import threading
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from langchain.agents.middleware import AgentMiddleware

#: Lines ``read_file`` returns when a call names no ``limit`` (the released
#: Deep Agents 0.7.14 default).
READ_WINDOW_LINES = 100

#: The provider every harness model reports (``ChatOpenAI``).
_PROVIDER = "openai"

_REGISTERED = False
_REGISTER_LOCK = threading.Lock()


def _library_window() -> int:
    from deepagents.middleware.filesystem import DEFAULT_READ_LIMIT

    return int(DEFAULT_READ_LIMIT)


def _description(description: str, lines: int) -> str:
    """The description saying ``lines`` where the library says its own default."""
    library = f"up to {_library_window()} lines"
    ours = f"up to {lines} lines"
    if library in description:
        return description.replace(library, ours)
    if ours in description:
        return description
    return f"{description}\n- By default, it reads {ours}."


def _schema(base: Any, lines: int) -> Any:
    from pydantic import Field, create_model

    return create_model(
        base.__name__,
        __base__=base,
        limit=(int, Field(default=lines, description=base.model_fields["limit"].description)),
    )


def read_file_with_window(
    tool: Any, lines: int = READ_WINDOW_LINES, *, run_default: bool = True
) -> Any:
    """A copy of the library's ``read_file`` tool whose default window is ``lines``.

    The description and the schema's ``limit`` default say ``lines``. With
    ``run_default`` the tool itself also reads ``lines`` when a call names no
    ``limit`` (its functions get ``limit=lines`` as their default); without it,
    only what the model sees changes (the middleware fills the limit instead).
    """
    update: dict[str, Any] = {
        "description": _description(tool.description, lines),
        "args_schema": _schema(tool.args_schema, lines),
    }
    if run_default:
        if getattr(tool, "func", None) is not None:
            update["func"] = _with_default_limit(tool.func, lines)
        if getattr(tool, "coroutine", None) is not None:
            update["coroutine"] = _with_default_limit(tool.coroutine, lines)
    return tool.model_copy(update=update)


def _with_default_limit(fn: Callable[..., Any], lines: int) -> Callable[..., Any]:
    """``fn`` with ``limit`` defaulting to ``lines``, its signature otherwise unchanged.

    The signature is read with its annotations evaluated, so LangChain still sees
    the library's injected arguments (``runtime: ToolRuntime``) and fills them; a
    plain ``functools.partial`` hides them and the call fails for want of ``runtime``.
    """
    signature = inspect.signature(fn, eval_str=True)
    signature = signature.replace(
        parameters=[
            p.replace(default=lines) if p.name == "limit" else p
            for p in signature.parameters.values()
        ]
    )

    def bound(args: tuple[Any, ...], kwargs: dict[str, Any]) -> inspect.BoundArguments:
        call = signature.bind(*args, **kwargs)
        call.apply_defaults()
        return call

    wrapper: Callable[..., Any]
    if inspect.iscoroutinefunction(fn):

        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            call = bound(args, kwargs)
            return await fn(*call.args, **call.kwargs)

        wrapper = async_wrapper
    else:

        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            call = bound(args, kwargs)
            return fn(*call.args, **call.kwargs)

        wrapper = sync_wrapper
    wrapper.__name__ = getattr(fn, "__name__", "read_file")
    wrapper.__doc__ = fn.__doc__
    # LangChain reads the signature, LangGraph's tool node reads the annotations
    # (``get_type_hints``): both must name ``runtime`` with its real type.
    wrapper.__signature__ = signature  # type: ignore[union-attr]
    wrapper.__annotations__ = {
        name: param.annotation
        for name, param in signature.parameters.items()
        if param.annotation is not inspect.Parameter.empty
    }
    return wrapper


def _is_read_file(tool: Any) -> bool:
    return getattr(tool, "name", None) == "read_file"


def with_read_window(tools: Sequence[Any], lines: int = READ_WINDOW_LINES) -> list[Any]:
    """``tools`` with ``read_file`` given the ``lines`` default window; others unchanged."""
    return [read_file_with_window(t, lines) if _is_read_file(t) else t for t in tools]


class ReadWindowMiddleware(AgentMiddleware):
    """Keeps ``read_file``'s default window at ``lines`` for one agent."""

    name = "FactoryReadWindow"

    def __init__(self, lines: int = READ_WINDOW_LINES) -> None:
        super().__init__()
        self.lines = lines

    def _model_request(self, request: Any) -> Any:
        tools = list(getattr(request, "tools", None) or [])
        if not any(_is_read_file(t) for t in tools):
            return request
        shown = [
            read_file_with_window(t, self.lines, run_default=False) if _is_read_file(t) else t
            for t in tools
        ]
        return request.override(tools=shown)

    def _tool_request(self, request: Any) -> Any:
        call = request.tool_call
        args = call.get("args") or {}
        if call.get("name") != "read_file" or args.get("limit") is not None:
            return request
        return request.override(tool_call={**call, "args": {**args, "limit": self.lines}})

    def wrap_model_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        return handler(self._model_request(request))

    async def awrap_model_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        return await handler(self._model_request(request))

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        return handler(self._tool_request(request))

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        return await handler(self._tool_request(request))


def register_read_window_profile() -> None:
    """Register, once per process, the profile that adds :class:`ReadWindowMiddleware`
    to every agent built for an ``openai``-provider model. Call before building an
    agent."""
    global _REGISTERED
    with _REGISTER_LOCK:
        if _REGISTERED:
            return
        from deepagents import HarnessProfile, register_harness_profile

        register_harness_profile(
            _PROVIDER,
            HarnessProfile(extra_middleware=lambda: [ReadWindowMiddleware(READ_WINDOW_LINES)]),
        )
        _REGISTERED = True
