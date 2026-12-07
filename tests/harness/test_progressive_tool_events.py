"""Progressive native tool evidence from the live LangChain callback path."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from guardkitfactory.harness.langgraph_harness import (
    LangGraphHarness,
    NativeToolEvent,
    _ModelActivityCallbackHandler,
)


def test_callback_emits_correlated_structured_tool_boundaries() -> None:
    events: list[NativeToolEvent] = []
    handler = _ModelActivityCallbackHandler(None, events.append)
    run_id = uuid4()
    parent_id = uuid4()
    error_id = uuid4()

    handler.on_tool_start(
        {"name": "generic_reader"},
        "fallback",
        run_id=run_id,
        parent_run_id=parent_id,
        inputs={"path": "skills/naïve/SKILL.md", "lines": [1, 2]},
    )
    handler.on_tool_end(
        ToolMessage(
            content="café ✓",
            tool_call_id="tool-call-1",
            artifact={"rows": [{"count": 64}]},
        ),
        run_id=run_id,
        parent_run_id=parent_id,
    )
    handler.on_tool_start(
        {"name": "generic_execute"},
        "run failing check",
        run_id=error_id,
        parent_run_id=parent_id,
    )
    handler.on_tool_error(
        ValueError("bad ünicode"),
        run_id=error_id,
        parent_run_id=parent_id,
    )

    assert [event.phase for event in events] == ["start", "end", "start", "error"]
    assert {event.run_id for event in events} == {str(run_id), str(error_id)}
    assert {event.parent_run_id for event in events} == {str(parent_id)}
    assert events[0].tool_name == "generic_reader"
    assert events[0].payload == {
        "path": "skills/naïve/SKILL.md",
        "lines": [1, 2],
    }
    assert events[1].tool_name == "generic_reader"
    assert events[2].tool_name == "generic_execute"
    assert events[3].tool_name == "generic_execute"
    assert events[1].payload["content"] == "café ✓"
    assert events[1].payload["artifact"] == {"rows": [{"count": 64}]}
    assert events[3].payload == {
        "type": "ValueError",
        "message": "bad ünicode",
    }


def test_failing_sink_is_counted_and_the_callback_returns() -> None:
    def fail(_event: NativeToolEvent) -> None:
        raise OSError("disk unavailable")

    handler = _ModelActivityCallbackHandler(None, fail)

    handler.on_tool_start({"name": "reader"}, "payload", run_id=uuid4())

    assert handler.raise_error is False
    assert handler.sink_failures == 1


def test_failing_sink_still_reaches_a_completed_turn() -> None:
    def fail(_event: NativeToolEvent) -> None:
        raise OSError("disk unavailable")

    harness = LangGraphHarness(model="ignored", on_native_tool_event=fail)

    async def ainvoke(_input: dict, *, config: dict) -> dict:
        handler = config["callbacks"][0]
        handler.on_tool_start({"name": "reader"}, "payload", run_id=uuid4())
        return {"messages": [AIMessage(content="done")]}

    fake_agent = MagicMock(name="deep_agent")
    fake_agent.ainvoke = ainvoke

    async def scenario() -> list[object]:
        with patch(
            "guardkitfactory.harness.langgraph_harness.create_deep_agent",
            return_value=fake_agent,
        ):
            return [
                event
                async for event in harness.invoke(
                    prompt="review",
                    role="coach",
                    tools=[],
                    cwd=Path.cwd(),
                    timeout_seconds=30,
                )
            ]

    events = asyncio.run(scenario())

    assert any(getattr(event, "text", None) == "done" for event in events)


def test_tool_start_is_persistable_before_inflight_cancellation() -> None:
    events: list[NativeToolEvent] = []
    harness = LangGraphHarness(
        model="ignored",
        on_native_tool_event=events.append,
    )
    started = asyncio.Event()

    async def hanging_ainvoke(_input: dict, *, config: dict) -> dict:
        handler = config["callbacks"][0]
        handler.on_tool_start(
            {"name": "generic_reader"},
            '{"path":"guide.md"}',
            run_id=uuid4(),
        )
        started.set()
        await asyncio.sleep(3600)
        return {"messages": []}

    fake_agent = MagicMock(name="hanging_deep_agent")
    fake_agent.ainvoke = hanging_ainvoke

    async def scenario() -> None:
        with patch(
            "guardkitfactory.harness.langgraph_harness.create_deep_agent",
            return_value=fake_agent,
        ):
            stream = harness.invoke(
                prompt="inspect project guidance",
                role="coach",
                tools=[],
                cwd=Path.cwd(),
                timeout_seconds=30,
            )

            async def consume() -> None:
                async for _ in stream:
                    pass

            consumer = asyncio.create_task(consume())
            await started.wait()
            assert len(events) == 1
            await harness.cancel()
            with suppress(asyncio.CancelledError):
                await consumer

    asyncio.run(scenario())

    assert events[0].phase == "start"
    assert events[0].tool_name == "generic_reader"
    assert events[0].payload == '{"path":"guide.md"}'
    assert harness._ainvoke_task is None


# ---------------------------------------------------------------------------
# 5 December 2026: model calls and replies are recorded as they happen, with a
# UTC time on every event, so a run cut off at its time limit still leaves
# what the model said and thought.
# ---------------------------------------------------------------------------


class _ScriptedChatModel(BaseChatModel):
    """A chat model answering from a list; with none left it never answers."""

    replies: list[AIMessage] = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(
        self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> ChatResult:
        raise NotImplementedError("the tests call the model asynchronously")

    async def _agenerate(
        self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> ChatResult:
        if not self.replies:
            await asyncio.sleep(3600)
        return ChatResult(generations=[ChatGeneration(message=self.replies.pop(0))])


def _tool_asking_reply() -> AIMessage:
    return AIMessage(
        content="I will read the guide first.",
        additional_kwargs={"reasoning_content": "The guide says where the tests live."},
        tool_calls=[{"name": "read_file", "args": {"path": "guide.md"}, "id": "call-1"}],
        response_metadata={"finish_reason": "tool_calls"},
        usage_metadata={"input_tokens": 1200, "output_tokens": 85, "total_tokens": 1285},
    )


def _assert_utc_time(event: NativeToolEvent) -> None:
    stamp = datetime.fromisoformat(event.time)
    assert stamp.utcoffset() == timedelta(0)


def test_reply_records_text_thinking_tool_calls_stop_reason_and_tokens() -> None:
    events: list[NativeToolEvent] = []
    handler = _ModelActivityCallbackHandler(None, events.append)
    model = _ScriptedChatModel(replies=[_tool_asking_reply()])

    asyncio.run(
        model.ainvoke(
            [
                SystemMessage(content="SYSTEM PROMPT TEXT"),
                HumanMessage(content="THE TASK TEXT"),
            ],
            config={"callbacks": [handler]},
        )
    )

    assert [event.phase for event in events] == ["call", "reply"]
    call, reply = events
    assert call.payload == {"messages": 2}
    assert call.tool_name is None and reply.tool_name is None
    assert call.run_id == reply.run_id != ""
    assert reply.payload["text"] == "I will read the guide first."
    assert reply.payload["thinking"] == "The guide says where the tests live."
    assert reply.payload["tool_calls"] == [{"name": "read_file", "id": "call-1"}]
    assert reply.payload["stop_reason"] == "tool_calls"
    assert reply.payload["usage"]["input_tokens"] == 1200
    assert reply.payload["usage"]["output_tokens"] == 85
    for event in events:
        _assert_utc_time(event)
    # The conversation sent with the call and the tool call's arguments are
    # never carried: the tool's own start event has the arguments.
    written = repr([event.payload for event in events])
    assert "SYSTEM PROMPT TEXT" not in written
    assert "THE TASK TEXT" not in written
    assert "guide.md" not in written


def test_tool_events_carry_a_utc_time() -> None:
    events: list[NativeToolEvent] = []
    handler = _ModelActivityCallbackHandler(None, events.append)
    run_id = uuid4()

    handler.on_tool_start({"name": "read_file"}, '{"path": "a"}', run_id=run_id)
    handler.on_tool_end(ToolMessage(content="text", tool_call_id="c"), run_id=run_id)

    assert [event.phase for event in events] == ["start", "end"]
    for event in events:
        _assert_utc_time(event)


def test_a_failed_call_has_a_reply_naming_the_error() -> None:
    events: list[NativeToolEvent] = []
    handler = _ModelActivityCallbackHandler(None, events.append)
    run_id = uuid4()

    handler.on_chat_model_start({}, [[HumanMessage(content="x")]], run_id=run_id)
    handler.on_llm_error(ValueError("context window exceeded"), run_id=run_id)

    assert [event.phase for event in events] == ["call", "reply"]
    assert events[1].run_id == str(run_id)
    assert events[1].payload == {
        "stop_reason": "error",
        "error": {"type": "ValueError", "message": "context window exceeded"},
    }


def test_a_timed_out_call_has_a_reply_naming_the_error_and_one_ping() -> None:
    """A model client that gives up waiting raises TimeoutError (the same
    class as asyncio.TimeoutError on Python 3.11 and later). That call did
    end, so it gets its reply naming the error, like any other failure. Only
    a cancelled call is left without a reply."""
    events: list[NativeToolEvent] = []
    pings: list[int] = []
    handler = _ModelActivityCallbackHandler(lambda: pings.append(1), events.append)
    run_id = uuid4()

    handler.on_chat_model_start({}, [[HumanMessage(content="x")]], run_id=run_id)
    pings_before_timeout = len(pings)
    handler.on_llm_error(TimeoutError("the model did not answer in time"), run_id=run_id)

    assert len(pings) == pings_before_timeout + 1
    assert [event.phase for event in events] == ["call", "reply"]
    assert events[1].run_id == str(run_id)
    assert events[1].payload == {
        "stop_reason": "error",
        "error": {"type": "TimeoutError", "message": "the model did not answer in time"},
    }
    assert handler.sink_failures == 0


def test_a_cancelled_call_has_no_reply_and_makes_no_activity_ping() -> None:
    """A call cancelled because the run was stopped keeps its call row and
    gets no reply, so it still reads as running when the run stopped. Newer
    langchain-core versions report that cancellation through on_llm_error;
    this calls the handler directly, so it holds on every version. A real
    failure still gets its reply."""
    events: list[NativeToolEvent] = []
    pings: list[int] = []
    handler = _ModelActivityCallbackHandler(lambda: pings.append(1), events.append)
    cancelled = uuid4()
    failed = uuid4()

    handler.on_chat_model_start({}, [[HumanMessage(content="x")]], run_id=cancelled)
    pings_after_call = len(pings)
    handler.on_llm_error(asyncio.CancelledError(), run_id=cancelled)

    assert [event.phase for event in events] == ["call"]
    assert len(pings) == pings_after_call

    handler.on_chat_model_start({}, [[HumanMessage(content="y")]], run_id=failed)
    pings_before_failure = len(pings)
    handler.on_llm_error(ValueError("context window exceeded"), run_id=failed)

    assert len(pings) == pings_before_failure + 1
    assert [event.phase for event in events] == ["call", "call", "reply"]
    assert events[2].run_id == str(failed)
    assert events[2].payload == {
        "stop_reason": "error",
        "error": {"type": "ValueError", "message": "context window exceeded"},
    }
    assert handler.sink_failures == 0


def test_an_unreadable_reply_is_still_recorded() -> None:
    class Unreadable:
        @property
        def generations(self) -> Any:
            raise RuntimeError("no generations")

    events: list[NativeToolEvent] = []
    handler = _ModelActivityCallbackHandler(None, events.append)

    handler.on_llm_end(Unreadable(), run_id=uuid4())

    assert [event.phase for event in events] == ["reply"]
    assert events[0].payload == {
        "unreadable": "the reply could not be read: RuntimeError"
    }


def test_a_failing_sink_on_calls_and_replies_never_ends_the_run() -> None:
    pings: list[int] = []

    def fail(_event: NativeToolEvent) -> None:
        raise OSError("disk unavailable")

    handler = _ModelActivityCallbackHandler(lambda: pings.append(1), fail)
    model = _ScriptedChatModel(replies=[_tool_asking_reply()])

    reply = asyncio.run(
        model.ainvoke([HumanMessage(content="x")], config={"callbacks": [handler]})
    )

    assert reply.content == "I will read the guide first."
    assert handler.sink_failures == 2
    assert len(pings) >= 2


def test_without_an_evidence_sink_calls_and_replies_only_ping() -> None:
    pings: list[int] = []
    handler = _ModelActivityCallbackHandler(lambda: pings.append(1))
    model = _ScriptedChatModel(replies=[_tool_asking_reply()])

    asyncio.run(model.ainvoke([HumanMessage(content="x")], config={"callbacks": [handler]}))

    assert len(pings) == 2
    assert handler.sink_failures == 0


def test_a_run_cancelled_mid_call_leaves_its_calls_replies_and_tools() -> None:
    """The builder's run cut off at its time limit while the model is
    answering: everything before the cut-off is already recorded, and the
    call still running shows as a call with no reply."""
    events: list[NativeToolEvent] = []
    harness = LangGraphHarness(model="ignored", on_native_tool_event=events.append)
    model = _ScriptedChatModel(replies=[_tool_asking_reply()])
    second_call = asyncio.Event()

    async def builder_run(_input: dict, *, config: dict) -> dict:
        callbacks = {"callbacks": config["callbacks"]}
        await model.ainvoke([HumanMessage(content="task")], config=callbacks)
        handler = config["callbacks"][0]
        tool_run = uuid4()
        handler.on_tool_start({"name": "read_file"}, '{"path": "guide.md"}', run_id=tool_run)
        handler.on_tool_end(ToolMessage(content="guide", tool_call_id="call-1"), run_id=tool_run)
        second_call.set()
        await model.ainvoke([HumanMessage(content="task")], config=callbacks)
        return {"messages": []}

    fake_agent = MagicMock(name="cut_off_deep_agent")
    fake_agent.ainvoke = builder_run

    async def scenario() -> None:
        with patch(
            "guardkitfactory.harness.langgraph_harness.create_deep_agent",
            return_value=fake_agent,
        ):
            stream = harness.invoke(
                prompt="build the task",
                role="coach",
                tools=[],
                cwd=Path.cwd(),
                timeout_seconds=30,
            )

            async def consume() -> None:
                async for _ in stream:
                    pass

            consumer = asyncio.create_task(consume())
            waiter = asyncio.create_task(second_call.wait())
            await asyncio.wait({consumer, waiter}, return_when=asyncio.FIRST_COMPLETED)
            waiter.cancel()
            if consumer.done():
                consumer.result()  # the run ended before its second call: say why
            for _ in range(500):
                if len(events) == 5:
                    break
                await asyncio.sleep(0.01)
            await harness.cancel()
            with suppress(asyncio.CancelledError):
                await consumer

    asyncio.run(scenario())

    assert [event.phase for event in events] == ["call", "reply", "start", "end", "call"]
    assert events[1].payload["tool_calls"] == [{"name": "read_file", "id": "call-1"}]
    assert events[2].payload == '{"path": "guide.md"}'
    assert events[4].run_id != events[0].run_id
    for event in events:
        _assert_utc_time(event)
