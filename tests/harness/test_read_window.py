"""``read_file``'s default window stays at the released 100 lines (12 December 2026).

Deep Agents 0.7.44 raised it to 1,000 (upstream #8081). The upgrade is measured
alone, so every role keeps 100 when a call names no ``limit``: what the model is
shown (the description and the schema's default) and what it gets back. These
tests drive the real builder graph (deepagents-code) and a real reviewer-style
``create_deep_agent`` graph through fake provider HTTP and read every request.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from langchain_openai import ChatOpenAI

from guardkitfactory.harness.langgraph_harness import LangGraphHarness
from guardkitfactory.harness.read_window import (
    READ_WINDOW_LINES,
    register_read_window_profile,
    with_read_window,
)

from .test_dcode_harness import config, isolate, pytestmark, response, selected_skill_calls
from .test_player_skills_graph import _backend, _close_clients, _collect, _model, _scaffold

__all__ = ["isolate", "pytestmark"]

_ROWS = 300
_OWN_LIMIT = 250


def _big(repo: Path) -> Path:
    path = repo / "big.txt"
    path.write_text("".join(f"BIG_LINE_{i}\n" for i in range(1, _ROWS + 1)))
    return path


class ReadExchange:
    """Fake provider: optional opening calls, a read with no limit, a read naming
    its own limit, then an answer. Keeps every request that offers tools."""

    def __init__(self, opening: list[tuple[str, dict[str, Any]]], big: Path) -> None:
        self.calls = [
            *opening,
            ("read_file", {"file_path": str(big)}),
            ("read_file", {"file_path": str(big), "limit": _OWN_LIMIT}),
        ]
        self.bodies: list[dict[str, Any]] = []
        self.index = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not body.get("tools"):
            return response(body, text="summary", index=999)
        self.bodies.append(body)
        index = self.index
        self.index += 1
        if index >= len(self.calls):
            return response(body, text="done", index=index)
        return response(body, call=self.calls[index], index=index)


def _shown_read_file(body: dict[str, Any]) -> dict[str, Any]:
    [tool] = [t["function"] for t in body["tools"] if t["function"]["name"] == "read_file"]
    return tool


def _read_rows(body: dict[str, Any]) -> list[int]:
    """BIG_LINE rows in each tool result of the request, in order."""
    return [
        str(m.get("content", "")).count("BIG_LINE_")
        for m in body["messages"]
        if m.get("role") == "tool" and "BIG_LINE_" in str(m.get("content", ""))
    ]


def _assert_released_window(exchange: ReadExchange) -> None:
    shown = _shown_read_file(exchange.bodies[0])
    assert f"up to {READ_WINDOW_LINES} lines" in shown["description"]
    assert "up to 1000 lines" not in shown["description"]
    assert shown["parameters"]["properties"]["limit"]["default"] == READ_WINDOW_LINES
    assert _read_rows(exchange.bodies[-1]) == [READ_WINDOW_LINES, _OWN_LIMIT]


def test_the_builder_reads_100_lines_when_it_names_no_limit(tmp_path: Path) -> None:
    repo = _scaffold(tmp_path)
    big = _big(repo)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    exchange = ReadExchange(selected_skill_calls(repo), big)
    model, sync, async_ = _model(exchange)
    harness = LangGraphHarness(
        model, backend=_backend(repo), player_config=config(repo), recursion_limit=200
    )
    try:
        asyncio.run(_collect(harness, repo))
    finally:
        _close_clients(sync, async_)
    _assert_released_window(exchange)


def test_a_reviewer_graph_reads_100_lines_when_it_names_no_limit(tmp_path: Path) -> None:
    from deepagents import create_deep_agent
    from deepagents.backends.filesystem import FilesystemBackend

    big = _big(tmp_path)
    exchange = ReadExchange([], big)
    transport = httpx.MockTransport(exchange)
    with httpx.Client(transport=transport) as client:
        model = ChatOpenAI(
            model="a-local-model",
            base_url="http://fake.test/v1",
            api_key="synthetic-test",
            use_responses_api=False,
            http_client=client,
        )
        register_read_window_profile()
        backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=False)
        agent = create_deep_agent(model=model, backend=backend)
        agent.invoke({"messages": [{"role": "user", "content": "review big.txt"}]})
    _assert_released_window(exchange)


def test_registering_twice_adds_the_window_once(tmp_path: Path) -> None:
    from deepagents.profiles.harness.harness_profiles import (
        _get_harness_profile,
        _resolve_middleware_seq,
    )

    register_read_window_profile()
    register_read_window_profile()
    profile = _get_harness_profile("openai")
    assert profile is not None
    names = [m.name for m in _resolve_middleware_seq(profile.extra_middleware)]
    assert names.count("FactoryReadWindow") == 1


def test_a_tool_list_built_by_hand_gets_the_same_window(tmp_path: Path) -> None:
    from deepagents.backends.filesystem import FilesystemBackend
    from deepagents.middleware.filesystem import FilesystemMiddleware

    backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    tools = FilesystemMiddleware(backend=backend).tools
    out = with_read_window(tools)
    [read] = [t for t in out if t.name == "read_file"]
    assert f"up to {READ_WINDOW_LINES} lines" in read.description
    assert read.args_schema.model_fields["limit"].default == READ_WINDOW_LINES
    others = [t for t in out if t.name != "read_file"]
    assert others == [t for t in tools if t.name != "read_file"]


@pytest.mark.parametrize("run", ["sync", "async"])
def test_a_hand_built_tool_list_reads_100_lines_in_a_plain_agent(run: str, tmp_path: Path) -> None:
    """The planner's way: its own file tools in LangChain's ``create_agent``. The
    tool itself must read 100 lines (no middleware fills the limit there), and the
    library must still give it its ``runtime``."""
    from deepagents.backends.filesystem import FilesystemBackend
    from deepagents.middleware.filesystem import FilesystemMiddleware
    from langchain.agents import create_agent

    _big(tmp_path)
    exchange = ReadExchange([], tmp_path / "big.txt")
    exchange.calls = [
        ("read_file", {"file_path": "/big.txt"}),
        ("read_file", {"file_path": "/big.txt", "limit": _OWN_LIMIT}),
    ]
    backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    tools = with_read_window(FilesystemMiddleware(backend=backend).tools)
    question = {"messages": [{"role": "user", "content": "read big.txt"}]}
    transport = httpx.MockTransport(exchange)
    if run == "sync":
        with httpx.Client(transport=transport) as client:
            agent = create_agent(model=_fake_model(http_client=client), tools=tools)
            agent.invoke(question)
    else:

        async def ask() -> None:
            async with httpx.AsyncClient(transport=transport) as client:
                agent = create_agent(model=_fake_model(http_async_client=client), tools=tools)
                await agent.ainvoke(question)

        asyncio.run(ask())
    _assert_released_window(exchange)


def _fake_model(**clients: Any) -> ChatOpenAI:
    return ChatOpenAI(
        model="a-local-model",
        base_url="http://fake.test/v1",
        api_key="synthetic-test",
        use_responses_api=False,
        **clients,
    )


@pytest.mark.parametrize("lines", [READ_WINDOW_LINES, 400])
def test_the_window_is_one_number(lines: int, tmp_path: Path) -> None:
    from deepagents.backends.filesystem import FilesystemBackend
    from deepagents.middleware.filesystem import FilesystemMiddleware

    backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    tools = FilesystemMiddleware(backend=backend).tools
    [read] = [t for t in with_read_window(tools, lines) if t.name == "read_file"]
    assert f"up to {lines} lines" in read.description
    assert read.args_schema.model_fields["limit"].default == lines
