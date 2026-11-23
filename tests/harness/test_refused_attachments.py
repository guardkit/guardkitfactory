"""A refused attachment does not end the review (23 November 2026).

ai-transition docs/designs/end-review-refused-call-2026-11-23.md, step 3: the
end reviews of FEAT-D925 and FEAT-B15C were lost to one refused model call.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from guardkitfactory.harness.refused_attachments import (
    RefusedAttachmentMiddleware,
    is_refused_request,
    strip_attachments,
)


class Refused(Exception):
    """The shape of the model server's refusal: an HTTP status on the error."""

    def __init__(self, status_code: int = 400) -> None:
        super().__init__(
            f"Error code: {status_code} - string argument should contain only ASCII characters"
        )
        self.status_code = status_code


def _picture_reply() -> ToolMessage:
    return ToolMessage(
        content_blocks=[{"type": "image", "base64": "QUJD", "mime_type": "image/png"}],
        tool_call_id="call_1",
        name="read_file",
        additional_kwargs={"read_file_path": "/wt/logo.png"},
    )


class _Request:
    def __init__(self, messages: list[Any]) -> None:
        self.messages = messages

    def override(self, **kw: Any) -> _Request:
        return _Request(kw["messages"])


def _has_attachment(messages: list[Any]) -> bool:
    return any(
        isinstance(b, dict) and b.get("type") == "image"
        for m in messages
        for b in (m.content if isinstance(m.content, list) else [])
    )


def test_a_refusal_with_a_picture_is_sent_again_once_without_it() -> None:
    seen: list[list[Any]] = []

    def handler(request: _Request) -> str:
        seen.append(request.messages)
        if _has_attachment(request.messages):
            raise Refused()
        return "answer"

    layer = RefusedAttachmentMiddleware()
    request = _Request([HumanMessage("look"), _picture_reply()])

    assert layer.wrap_model_call(request, handler) == "answer"
    assert len(seen) == 2
    note = seen[1][1].content[0]
    assert note["type"] == "text" and "/wt/logo.png is not shown" in note["text"]


def test_later_calls_leave_attachments_out_without_a_wasted_call() -> None:
    calls: list[bool] = []

    def handler(request: _Request) -> str:
        calls.append(_has_attachment(request.messages))
        if calls[-1]:
            raise Refused()
        return "ok"

    layer = RefusedAttachmentMiddleware()
    layer.wrap_model_call(_Request([_picture_reply()]), handler)
    layer.wrap_model_call(_Request([_picture_reply(), AIMessage("next")]), handler)

    assert calls == [True, False, False]


def test_a_refusal_without_an_attachment_is_raised_as_before() -> None:
    def handler(request: _Request) -> str:
        raise Refused()

    with pytest.raises(Refused):
        RefusedAttachmentMiddleware().wrap_model_call(_Request([HumanMessage("x")]), handler)


def test_another_error_is_raised_as_before() -> None:
    def handler(request: _Request) -> str:
        raise Refused(status_code=500)

    with pytest.raises(Refused):
        RefusedAttachmentMiddleware().wrap_model_call(_Request([_picture_reply()]), handler)


def test_a_second_refusal_is_raised() -> None:
    def handler(request: _Request) -> str:
        raise Refused()

    with pytest.raises(Refused):
        RefusedAttachmentMiddleware().wrap_model_call(_Request([_picture_reply()]), handler)


def test_the_async_path_retries_the_same_way() -> None:
    async def handler(request: _Request) -> str:
        if _has_attachment(request.messages):
            raise Refused()
        return "answer"

    layer = RefusedAttachmentMiddleware()
    assert asyncio.run(layer.awrap_model_call(_Request([_picture_reply()]), handler)) == "answer"


def test_text_only_messages_are_untouched() -> None:
    messages = [HumanMessage("a"), AIMessage("b")]
    out, count = strip_attachments(messages)
    assert count == 0 and out[0] is messages[0] and out[1] is messages[1]


def test_the_status_is_read_from_the_response_too() -> None:
    class Response:
        status_code = 400

    exc = Exception("bad")
    exc.response = Response()  # type: ignore[attr-defined]
    assert is_refused_request(exc)
    assert not is_refused_request(Exception("no status"))


class _RefusesPictures(BaseChatModel):
    """Asks for the logo once, then answers; refuses any request holding a picture."""

    calls: list[bool] = []

    @property
    def _llm_type(self) -> str:
        return "refuses-pictures"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _RefusesPictures:
        return self

    def _generate(
        self, messages: list[Any], stop: Any = None, run_manager: Any = None, **kw: Any
    ) -> ChatResult:
        has_picture = _has_attachment(messages)
        self.calls.append(has_picture)
        if has_picture:
            raise Refused()
        if not any(isinstance(m, ToolMessage) for m in messages):
            reply = AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"file_path": self.path}, "id": "call_1"}
                ],
            )
        else:
            reply = AIMessage(content="FAULT none")
        return ChatResult(generations=[ChatGeneration(message=reply)])

    path: str = ""


def test_a_real_agent_reading_a_picture_finishes_after_a_refusal(tmp_path: Path) -> None:
    from deepagents import create_deep_agent
    from deepagents.backends.filesystem import FilesystemBackend

    (tmp_path / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    model = _RefusesPictures(path=str(tmp_path / "logo.png"), calls=[])
    agent = create_deep_agent(
        model=model,
        middleware=[RefusedAttachmentMiddleware()],
        backend=FilesystemBackend(root_dir=tmp_path, virtual_mode=False),
    )

    result = agent.invoke({"messages": [{"role": "user", "content": "review the logo"}]})

    assert result["messages"][-1].content == "FAULT none"
    assert model.calls == [False, True, False]
