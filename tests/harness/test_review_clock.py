"""The end review's clock (``harness/review_clock.py``, 24 November 2026).

ai-transition docs/designs/end-review-time-2026-11-24.md, arm 2. These tests
drive a real ``langchain.agents.create_agent`` graph (its real ToolNode) with
the clock and a scripted fake chat model; the command tool is a stand-in that
records the time limit it was given. The real shell, through the harness, is
tested in ``test_langgraph_harness.py``. No test calls a live endpoint.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool

from guardkitfactory.harness.review_clock import (
    EXECUTE_TOOL,
    ReviewClockMiddleware,
    time_note,
)

RAN: list[dict[str, Any]] = []


class _Model(GenericFakeChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any):  # type: ignore[override]
        return self


@tool
def execute(command: str, timeout: int | None = None) -> str:
    """Run a command (stand-in: records its limit)."""
    RAN.append({"command": command, "timeout": timeout})
    return f"ran {command}"


@tool
def read_file(file_path: str) -> str:
    """Read a file."""
    return f"contents of {file_path}"


def _call(name: str, args: dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _run(script: list[AIMessage], clock: ReviewClockMiddleware) -> list[ToolMessage]:
    RAN.clear()
    agent = create_agent(
        _Model(messages=iter(script)),
        tools=[execute, read_file],
        system_prompt="a prompt",
        middleware=[clock],
    )
    result = asyncio.run(agent.ainvoke({"messages": [{"role": "user", "content": "review it"}]}))
    return [m for m in result["messages"] if isinstance(m, ToolMessage)]


def test_the_time_note_says_the_minutes_left_in_plain_words() -> None:
    assert time_note(540.4) == "[Time: about 9 minutes left before your tool use stops.]"
    assert time_note(600) == "[Time: about 10 minutes left before your tool use stops.]"
    assert time_note(61) == "[Time: about 1 minute left before your tool use stops.]"
    assert "less than a minute left" in time_note(59.9)
    assert "Write your answer next" in time_note(5)
    assert "has stopped" in time_note(0) and "Write your answer now" in time_note(-3)


def test_there_is_no_time_note_before_the_last_ten_minutes() -> None:
    """25 November 2026, arm 2b: a note on every result from the start made the
    reviewer finish early in the arm 2 replay, so it comes only near the end."""
    assert time_note(600.5) == "" and time_note(1800) == ""
    clock = ReviewClockMiddleware(time.monotonic() + 1830, command_seconds=600)
    results = _run(
        [_call("read_file", {"file_path": "a.txt"}, "c0"), AIMessage("NO FAULTS")],
        clock,
    )
    assert [m.content for m in results] == ["contents of a.txt"]


def test_every_tool_result_in_the_last_ten_minutes_ends_with_the_minutes_left() -> None:
    clock = ReviewClockMiddleware(time.monotonic() + 570, command_seconds=600)
    results = _run(
        [
            _call("read_file", {"file_path": "a.txt"}, "c0"),
            _call(EXECUTE_TOOL, {"command": "make check", "timeout": 30}, "c1"),
            AIMessage("NO FAULTS"),
        ],
        clock,
    )
    assert [m.content.splitlines()[0] for m in results] == ["contents of a.txt", "ran make check"]
    for message in results:
        assert message.content.endswith("[Time: about 9 minutes left before your tool use stops.]")
    # A command that fits in the time left keeps its own limit.
    assert RAN == [{"command": "make check", "timeout": 30}]
    assert clock.limited == []


def test_a_command_near_the_cut_off_is_limited_to_the_time_left(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The FEFoNnc loss (23 November 2026): a five-minute command started just
    before the cut-off used the answer's time. Now it gets only the time left."""
    clock = ReviewClockMiddleware(time.monotonic() + 90.9, command_seconds=600)
    with caplog.at_level(logging.WARNING, logger="guardkitfactory.harness.review_clock"):
        results = _run(
            [
                _call(EXECUTE_TOOL, {"command": "npm test"}, "c0"),  # backend's own 600 s
                _call(EXECUTE_TOOL, {"command": "sleep 300", "timeout": 300}, "c1"),
                _call(EXECUTE_TOOL, {"command": "true", "timeout": 30}, "c2"),  # fits: unchanged
                AIMessage("NO FAULTS"),
            ],
            clock,
        )
    assert [r["command"] for r in RAN] == ["npm test", "sleep 300", "true"]
    assert 85 <= RAN[0]["timeout"] <= 90 and 85 <= RAN[1]["timeout"] <= 90
    assert RAN[2]["timeout"] == 30
    assert [(r["action"], r["own_limit_seconds"], r["command"]) for r in clock.limited] == [
        ("limited", 600, "npm test"),
        ("limited", 300, "sleep 300"),
    ]
    assert all(85 <= r["given_seconds"] <= 90 for r in clock.limited)
    records = [r for r in caplog.records if hasattr(r, "review_clock")]
    assert [r.review_clock["command"] for r in records] == ["npm test", "sleep 300"]
    assert "limited to" in records[0].getMessage() and "npm test" in records[0].getMessage()
    assert all("about 1 minute left" in m.content for m in results)


def test_a_command_asked_for_after_the_cut_off_is_not_run() -> None:
    clock = ReviewClockMiddleware(time.monotonic() - 5, command_seconds=600)
    results = _run(
        [
            _call(EXECUTE_TOOL, {"command": "sleep 300"}, "c0"),
            _call("read_file", {"file_path": "a.txt"}, "c1"),
            AIMessage("FAULT a.ts:1 :: x :: y"),
        ],
        clock,
    )
    assert RAN == []  # never started
    assert results[0].status == "error"
    assert results[0].content.startswith("Not run: your time for tool use is over.")
    assert [(r["action"], r["given_seconds"]) for r in clock.limited] == [("not run", 0)]
    # Other tools still answer (the time cut-off itself withdraws the tools
    # before the next model call); their result says the time is up.
    assert results[1].content.startswith("contents of a.txt")
    assert "your tool use has stopped" in results[1].content


def test_a_result_in_parts_gets_the_note_and_the_record_keeps_300_characters() -> None:
    """A result made of parts (a picture read) gets the note as a last text part;
    the long command is kept to 300 characters in the record."""
    from guardkitfactory.harness.review_clock import _with_note

    picture = {"type": "image", "base64": "AAAA", "mime_type": "image/png"}
    parts = ToolMessage(content=[picture], tool_call_id="x")
    noted = _with_note(parts, "[Time: n]")
    assert noted.content[-1] == {"type": "text", "text": "[Time: n]"}
    assert parts.content[-1]["type"] == "image"  # the original is not changed
    assert _with_note("not a message", "[Time: n]") == "not a message"

    clock = ReviewClockMiddleware(time.monotonic() + 30.5, command_seconds=600)
    _run([_call(EXECUTE_TOOL, {"command": "x" * 1000}, "c0"), AIMessage("NO FAULTS")], clock)
    assert len(clock.limited[0]["command"]) == 300
