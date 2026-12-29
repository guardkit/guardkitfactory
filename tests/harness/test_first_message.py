"""A reviewer keeps its first message through a shortened conversation (``first_message.py``).

ai-transition docs/designs/reviewer-keeps-its-brief-2026-12-28.md, change 1.
Each test builds a real graph through the harness (``LangGraphHarness.invoke``,
or ``_create_agent`` for the synchronous call path) with a chat model on a
stand-in transport. The model reports a token total over the summarisation
middleware's own trigger, so the library shortens the conversation exactly as
it does in a real review; the tests then read the next request the model was
sent. No test calls a live endpoint.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import langchain_openai
import pytest
from langchain.agents.middleware import AgentMiddleware

from guardkitfactory import LangGraphHarness
from guardkitfactory.harness import langgraph_harness
from guardkitfactory.harness.backend_config import build_autobuild_backend
from guardkitfactory.harness.first_message import KeepFirstMessageMiddleware

#: Over the summarisation middleware's own trigger for a model with no profile.
OVER = 180_000
BRIEF = "Review the change against these instructions and return the verdict JSON."
HELPER_BRIEF = "Read the file and say what it counts."
SUMMARY = "## SESSION INTENT\nThe review so far, summary {n}."
VERDICT = '{"verdict":"approve","findings":[]}'
READ_ONLY_TOOLS = ["Read", "Grep", "Glob"]
WRITE_TOOLS = ["Read", "Write", "Edit", "Bash", "Grep", "Glob"]


class _Today(AgentMiddleware):
    """Stands where the new layer stands, and does nothing: the request as sent today."""


def _worktree(tmp_path: Path) -> Path:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "counter.txt").write_text("one\ntwo\nthree\n")
    return worktree


def _read(worktree: Path, offset: int) -> tuple[str, dict[str, Any]]:
    return ("read_file", {"file_path": str(worktree / "counter.txt"), "offset": offset})


class _Model:
    """Answers each request: summary calls with a summary, others from a script.

    A step is ``(tool name, arguments, reported total tokens)``; when the
    script is used up, or the request offers no tools, the answer is
    ``VERDICT``.
    """

    def __init__(self, steps: list[tuple[str, dict[str, Any], int]]) -> None:
        self.steps = list(steps)
        self.bodies: list[dict[str, Any]] = []
        self.summaries = 0
        self.transport = httpx.MockTransport(self._handle)

    @staticmethod
    def is_summary_call(body: dict[str, Any]) -> bool:
        return not body.get("tools") and len(body["messages"]) == 1

    def _response(self, message: dict[str, Any], finish: str, total: int) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": f"chatcmpl-{len(self.bodies)}",
                "object": "chat.completion",
                "created": 1,
                "model": "stand-in-model",
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": {
                    "prompt_tokens": total - 1,
                    "completion_tokens": 1,
                    "total_tokens": total,
                },
            },
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        if self.is_summary_call(body):
            self.summaries += 1
            text = SUMMARY.format(n=self.summaries)
            return self._response({"role": "assistant", "content": text}, "stop", 20)
        if body.get("tools") and self.steps:
            name, arguments, total = self.steps.pop(0)
            call = {
                "id": f"call-{len(self.bodies)}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
            return self._response(
                {"role": "assistant", "content": None, "tool_calls": [call]},
                "tool_calls",
                total,
            )
        return self._response({"role": "assistant", "content": VERDICT}, "stop", 20)

    def chat_model(self) -> Any:
        return langchain_openai.ChatOpenAI(
            model="stand-in-model",
            base_url="http://model.test/v1",
            api_key="local-test-key",
            http_client=httpx.Client(transport=self.transport),
            http_async_client=httpx.AsyncClient(transport=self.transport),
            max_retries=0,
        )


def _through_harness(
    monkeypatch: pytest.MonkeyPatch,
    worktree: Path,
    model: _Model,
    *,
    tools: list[str],
    prompt: str = BRIEF,
) -> list[dict[str, Any]]:
    """Run one review turn through ``LangGraphHarness.invoke`` (its async path)."""
    real = langchain_openai.ChatOpenAI

    def _chat_model(**kwargs: Any) -> Any:
        for key in ("http_client", "http_async_client", "http_socket_options"):
            kwargs.pop(key, None)
        return real(
            **kwargs,
            http_client=httpx.Client(transport=model.transport),
            http_async_client=httpx.AsyncClient(transport=model.transport),
            http_socket_options=(),
            max_retries=0,
        )

    from guardkitfactory.harness.reasoning_replay import ReasoningReplayChatOpenAI

    real_replay = ReasoningReplayChatOpenAI

    def _replay_model(**kwargs: Any) -> Any:
        for key in ("http_client", "http_async_client", "http_socket_options"):
            kwargs.pop(key, None)
        return real_replay(
            **kwargs,
            http_client=httpx.Client(transport=model.transport),
            http_async_client=httpx.AsyncClient(transport=model.transport),
            http_socket_options=(),
            max_retries=0,
        )

    monkeypatch.setenv("OPENAI_BASE_URL", "http://model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "local-test-key")
    harness = LangGraphHarness(
        model="openai:stand-in-model",
        backend=build_autobuild_backend(worktree),
        recursion_limit=120,
    )

    async def _collect() -> None:
        with (
            patch("langchain_openai.ChatOpenAI", side_effect=_chat_model),
            patch(
                "guardkitfactory.harness.reasoning_replay.ReasoningReplayChatOpenAI",
                side_effect=_replay_model,
            ),
        ):
            async for _event in harness.invoke(
                prompt=prompt, role="coach", tools=tools, cwd=worktree, timeout_seconds=600
            ):
                pass

    asyncio.run(_collect())
    return model.bodies


def _user_texts(body: dict[str, Any]) -> list[str]:
    return [m["content"] for m in body["messages"] if m["role"] == "user"]


def _first_user(bodies: list[dict[str, Any]]) -> str:
    return _user_texts(bodies[0])[0]


def _after_summary(bodies: list[dict[str, Any]], n: int) -> dict[str, Any]:
    """The request sent next after the n-th summary call (1-based)."""
    summary_calls = [i for i, b in enumerate(bodies) if _Model.is_summary_call(b)]
    return bodies[summary_calls[n - 1] + 1]


def _brief_kept(body: dict[str, Any], first: str, summary: str) -> None:
    """The first message once, at the front, word for word, the summary after it."""
    messages = body["messages"]
    assert messages[0]["role"] == "system"
    assert messages[1] == {"role": "user", "content": first}
    assert messages[2]["role"] == "user" and summary in messages[2]["content"]
    assert sum(m.get("content") == first for m in messages) == 1
    assert json.dumps(body).count(json.dumps(first)[1:-1]) == 1


def _shortened_twice(worktree: Path) -> list[tuple[str, dict[str, Any], int]]:
    """A script: five reads, the fifth over the trigger; three more, the third over it."""
    reads = [_read(worktree, n) for n in range(1, 9)]
    totals = [1_000, 1_000, 1_000, 1_000, OVER, 1_000, 1_000, OVER]
    return [(name, args, t) for (name, args), t in zip(reads, totals, strict=True)]


def _same(body: dict[str, Any], other: dict[str, Any]) -> bool:
    """Equal, but for the random name of the file the summary's history was saved to."""

    def text(b: dict[str, Any]) -> str:
        return re.sub(r"session_[0-9a-f]+", "session_", json.dumps(b, sort_keys=True))

    return text(body) == text(other)


def _without_the_layer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(langgraph_harness, "KeepFirstMessageMiddleware", _Today)


@pytest.mark.parametrize("tools", [READ_ONLY_TOOLS, WRITE_TOOLS], ids=["read-only", "end-review"])
def test_after_two_shortenings_the_first_message_leads_each_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tools: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    worktree = _worktree(tmp_path)
    model = _Model(_shortened_twice(worktree))
    with caplog.at_level(logging.INFO, logger="guardkitfactory.harness.first_message"):
        bodies = _through_harness(monkeypatch, worktree, model, tools=tools)
    first = _first_user(bodies)
    assert BRIEF in first
    assert model.summaries == 2
    # The library's own trigger shortened it: the request after each summary
    # holds the summary and not the older messages.
    _brief_kept(_after_summary(bodies, 1), first, SUMMARY.format(n=1))
    second = _after_summary(bodies, 2)
    _brief_kept(second, first, SUMMARY.format(n=2))
    assert SUMMARY.format(n=1) not in json.dumps(second)
    # Every request after the first shortening leads with it; the summary
    # calls themselves are one message, as before.
    first_summary = next(i for i, b in enumerate(bodies) if _Model.is_summary_call(b))
    for body in bodies[first_summary + 1 :]:
        if not _Model.is_summary_call(body):
            assert body["messages"][1] == {"role": "user", "content": first}
    lines = [r.getMessage() for r in caplog.records if "put back at the front" in r.getMessage()]
    later = [b for b in bodies[first_summary + 1 :] if not _Model.is_summary_call(b)]
    assert len(lines) == len(later)  # one line for each call that had it put back
    assert all(f"({len(first)} characters)" in line for line in lines)


@pytest.mark.parametrize("tools", [READ_ONLY_TOOLS, WRITE_TOOLS], ids=["read-only", "end-review"])
def test_a_shortened_request_differs_from_todays_by_the_first_message_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tools: list[str]
) -> None:
    worktree = _worktree(tmp_path)
    now = _through_harness(monkeypatch, worktree, _Model(_shortened_twice(worktree)), tools=tools)
    _without_the_layer(monkeypatch)
    today = _through_harness(monkeypatch, worktree, _Model(_shortened_twice(worktree)), tools=tools)
    assert len(now) == len(today)
    first = _first_user(now)
    first_summary = next(i for i, b in enumerate(now) if _Model.is_summary_call(b))
    for index, (body, before) in enumerate(zip(now, today, strict=True)):
        if index <= first_summary or _Model.is_summary_call(body):
            assert _same(body, before), index
        else:
            assert before["messages"][1]["content"] != first
            system, *rest = before["messages"]
            expected = {**before, "messages": [system, {"role": "user", "content": first}, *rest]}
            assert _same(body, expected), index


@pytest.mark.parametrize("tools", [READ_ONLY_TOOLS, WRITE_TOOLS], ids=["read-only", "end-review"])
def test_with_no_shortening_every_request_is_as_today(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tools: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    worktree = _worktree(tmp_path)

    def script() -> list[tuple[str, dict[str, Any], int]]:
        return [(name, args, 1_000) for name, args in (_read(worktree, n) for n in range(1, 9))]

    with caplog.at_level(logging.INFO, logger="guardkitfactory.harness.first_message"):
        now = _through_harness(monkeypatch, worktree, _Model(script()), tools=tools)
    _without_the_layer(monkeypatch)
    today = _through_harness(monkeypatch, worktree, _Model(script()), tools=tools)
    assert len(now) == 9
    assert now == today
    assert not [r for r in caplog.records if "put back at the front" in r.getMessage()]


def test_the_helper_keeps_its_own_first_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end review's general-purpose helper (the ``task`` tool) is shortened
    inside the review; its next request leads with the helper's own first
    message, not the review's."""
    worktree = _worktree(tmp_path)
    start = [("task", {"description": HELPER_BRIEF, "subagent_type": "general-purpose"}, 1_000)]
    reads = [_read(worktree, n) for n in range(1, 6)]
    totals = [1_000] * 4 + [OVER]
    script = [*start, *[(n, a, t) for (n, a), t in zip(reads, totals, strict=True)]]
    model = _Model(script)
    bodies = _through_harness(monkeypatch, worktree, model, tools=WRITE_TOOLS)
    assert model.summaries == 1
    helper_first = _user_texts(bodies[1])[0]
    assert helper_first == HELPER_BRIEF
    after = _after_summary(bodies, 1)
    _brief_kept(after, HELPER_BRIEF, SUMMARY.format(n=1))
    assert BRIEF not in json.dumps(after)
    # The review's own last request (after the helper answered) was never shortened.
    review_last = bodies[-1]
    assert review_last["messages"][1]["content"] == _first_user(bodies)
    assert sum(BRIEF in (m.get("content") or "") for m in review_last["messages"]) == 1


def test_every_reviewer_graph_and_the_helper_carry_the_layer(tmp_path: Path) -> None:
    """The layer is in each list given to ``create_deep_agent``, ahead of the
    tool limit, one of its own per graph. That it sits inside the library's
    summarisation middleware is shown by the tests above: outside it, it would
    see the stored conversation, which always holds the first message, and the
    shortened requests would lack it."""
    worktree = _worktree(tmp_path)
    harness = LangGraphHarness(model="ignored", backend=build_autobuild_backend(worktree))
    from guardkitfactory.harness.langgraph_harness import read_only_allowlist
    from guardkitfactory.harness.tool_loop import ToolLoopGuardMiddleware

    with patch.object(langgraph_harness, "create_deep_agent") as create:
        harness._create_agent(
            role="coach", cwd=worktree, resolved_model="m",
            allowed_tools=read_only_allowlist(READ_ONLY_TOOLS, "coach"),
        )
        harness._create_agent(role="coach", cwd=worktree, resolved_model="m", deadline=123.0)
    read_only, end_review = (c.kwargs for c in create.call_args_list)
    (helper,) = end_review["subagents"]
    assert helper["name"] == "general-purpose"
    lists = [read_only["middleware"], end_review["middleware"], helper["middleware"]]
    layers = []
    for middleware in lists:
        (layer,) = [m for m in middleware if isinstance(m, KeepFirstMessageMiddleware)]
        guard = next(m for m in middleware if isinstance(m, ToolLoopGuardMiddleware))
        assert middleware.index(layer) == middleware.index(guard) - 1
        layers.append(layer)
    assert len({id(layer) for layer in layers}) == 3


def test_the_synchronous_path_keeps_the_first_message(tmp_path: Path) -> None:
    """``invoke`` (not ``ainvoke``) on the end-review graph the harness builds."""
    worktree = _worktree(tmp_path)
    model = _Model(_shortened_twice(worktree))
    harness = LangGraphHarness(model="ignored", backend=build_autobuild_backend(worktree))
    graph = harness._create_agent(
        role="coach", cwd=worktree, resolved_model=model.chat_model(), deadline=10**10
    )
    graph.invoke(
        {"messages": [{"role": "user", "content": BRIEF}]}, config={"recursion_limit": 120}
    )
    assert model.summaries == 2
    _brief_kept(_after_summary(model.bodies, 1), BRIEF, SUMMARY.format(n=1))
    _brief_kept(_after_summary(model.bodies, 2), BRIEF, SUMMARY.format(n=2))


def test_the_layer_alone_puts_back_only_a_missing_first_message() -> None:
    from langchain_core.messages import AIMessage, HumanMessage

    first = HumanMessage(content="the brief", id="m0")
    summary = HumanMessage(content="## SESSION INTENT")
    later = AIMessage(content="later", id="m5")
    sent: list[Any] = []

    class _Request:
        def __init__(self, messages: list[Any]) -> None:
            self.messages = messages
            self.state = {"messages": [first, AIMessage(content="a", id="m1"), later]}

        def override(self, *, messages: list[Any]) -> _Request:
            return _Request(messages)

    handler: Callable[[Any], Any] = lambda request: sent.append(request.messages)  # noqa: E731
    layer = KeepFirstMessageMiddleware()
    layer.wrap_model_call(_Request([first, later]), handler)
    layer.wrap_model_call(_Request([summary, later]), handler)
    asyncio.run(_awrap(layer, _Request([summary, later]), handler))
    assert sent == [[first, later], [first, summary, later], [first, summary, later]]
    assert layer.restored == 2


async def _awrap(layer: KeepFirstMessageMiddleware, request: Any, handler: Any) -> Any:
    async def _handler(r: Any) -> Any:
        return handler(r)

    return await layer.awrap_model_call(request, _handler)


def _last_call_at_the_time_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Model:
    """The end-review graph, its time limit passing once the conversation has
    been shortened: the harness's tool limit then makes one last call with no
    tools, its messages written out and neighbouring user messages joined."""
    from guardkitfactory.harness import tool_loop

    worktree = _worktree(tmp_path)
    model = _Model(_shortened_twice(worktree))
    clock = SimpleNamespace(monotonic=lambda: 2.0 if model.summaries else 0.0)
    monkeypatch.setattr(tool_loop, "time", clock)
    harness = LangGraphHarness(model="ignored", backend=build_autobuild_backend(worktree))
    graph = harness._create_agent(
        role="coach", cwd=worktree, resolved_model=model.chat_model(), deadline=1.0
    )
    graph.invoke(
        {"messages": [{"role": "user", "content": BRIEF}]}, config={"recursion_limit": 120}
    )
    assert model.summaries == 1
    return model


def test_at_the_time_limit_after_a_shortening_the_last_call_begins_with_the_brief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _last_call_at_the_time_limit(tmp_path, monkeypatch)
    last = model.bodies[-1]
    assert model.bodies.index(last) == _summary_index(model.bodies) + 1
    assert not last.get("tools")
    first_user = _user_texts(last)[0]
    assert first_user.startswith(BRIEF + "\n\n")
    assert SUMMARY.format(n=1) in first_user[len(BRIEF) :]
    assert json.dumps(last).count(json.dumps(BRIEF)[1:-1]) == 1

    _without_the_layer(monkeypatch)
    (tmp_path / "today").mkdir()
    today = _last_call_at_the_time_limit(tmp_path / "today", monkeypatch).bodies[-1]
    assert not today.get("tools")
    assert not _user_texts(today)[0].startswith(BRIEF)


def _summary_index(bodies: list[dict[str, Any]]) -> int:
    return next(i for i, b in enumerate(bodies) if _Model.is_summary_call(b))
