"""The gateway's "too long" reply reaches Deep Agents' overflow recovery (12 December 2026).

Every factory seat calls the model through the LiteLLM gateway. When a request is
longer than the model allows, the model server refuses it and the gateway passes
the refusal on in its own words. The body below is the gateway's reply, captured
by running the gateway's installed version (LiteLLM 1.95.0, same package versions
as the live host) against a stand-in model server that answered with a real
refusal copied from the gateway's log (/opt/litellm/litellm.log). These tests
feed that exact reply to ``ChatOpenAI`` and to a real ``create_deep_agent`` graph
and check that the library summarises the older conversation and retries, rather
than ending the run with an error. No model is called.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import AIMessage, HumanMessage
from langchain_openai import ChatOpenAI

from .test_dcode_harness import isolate, pytestmark, response

__all__ = ["isolate", "pytestmark"]

# The gateway's reply (status 400), field for field, for the model server's refusal
# recorded in the gateway's log on the live host (vLLM's wording).
GATEWAY_TOO_LONG = {
    "error": {
        "message": (
            "litellm.ContextWindowExceededError: litellm.BadRequestError: ContextWi"
            "ndowExceededError: OpenAIException - This model's maximum context leng"
            "th is 32768 tokens. However, you requested 16384 output tokens and you"
            "r prompt contains at least 16385 input tokens, for a total of at least"
            " 32769 tokens. Please reduce the length of the input prompt or the num"
            "ber of requested output tokens. (parameter=input_tokens, value=16385)\n"
            "model=flash-next-t06. context_window_fallbacks=None. fallbacks=None.\n\n"
            "Set 'context_window_fallback' - https://docs.litellm.ai/docs/routing#f"
            "allbacks. Received Model Group=flash-next-t06\nAvailable Model Group Fa"
            "llbacks=None"
        ),
        "type": None,
        "param": None,
        "code": "400",
    }
}

# The same, for the other refusal shape in the log (a llama.cpp model server).
GATEWAY_TOO_LONG_LLAMACPP = {
    "error": {
        "message": (
            "litellm.ContextWindowExceededError: litellm.BadRequestError: ContextWi"
            "ndowExceededError: OpenAIException - request (152665 tokens) exceeds t"
            "he available context size (131072 tokens), try increasing it\nmodel=lla"
            "macpp-seat. context_window_fallbacks=None. fallbacks=None.\n\nSet 'conte"
            "xt_window_fallback' - https://docs.litellm.ai/docs/routing#fallbacks. "
            "Received Model Group=llamacpp-seat\nAvailable Model Group Fallbacks=Non"
            "e"
        ),
        "type": None,
        "param": None,
        "code": "400",
    }
}


def _model(client: httpx.Client) -> ChatOpenAI:
    return ChatOpenAI(
        model="flash-next-t06",
        base_url="http://gateway.test/v1",
        api_key="synthetic-test",
        use_responses_api=False,
        max_retries=0,
        http_client=client,
    )


_BODIES = pytest.mark.parametrize(
    "body", [GATEWAY_TOO_LONG, GATEWAY_TOO_LONG_LLAMACPP], ids=["vllm", "llamacpp"]
)


@_BODIES
def test_the_gateways_too_long_reply_is_a_context_overflow(body: dict[str, Any]) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(400, json=body))
    with httpx.Client(transport=transport) as client:
        with pytest.raises(ContextOverflowError):
            _model(client).invoke("hello")


class Gateway:
    """Refuses the first tool-offering call as too long, then answers.

    A call without tools is the library's summary request."""

    def __init__(self, body: dict[str, Any]) -> None:
        self.body = body
        self.with_tools: list[dict[str, Any]] = []
        self.summaries = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not body.get("tools"):
            self.summaries += 1
            return response(body, text="SUMMARY_OF_EARLIER_WORK", index=900 + self.summaries)
        self.with_tools.append(body)
        if len(self.with_tools) == 1:
            return httpx.Response(400, json=self.body)
        return response(body, text="done", index=len(self.with_tools))


def _history(turns: int) -> list[Any]:
    messages: list[Any] = []
    for i in range(turns):
        messages.append(HumanMessage(f"earlier question {i}"))
        messages.append(AIMessage(f"earlier answer {i}"))
    messages.append(HumanMessage("review the change"))
    return messages


@_BODIES
def test_a_deep_agent_summarises_and_retries_after_the_gateways_too_long_reply(
    body: dict[str, Any], tmp_path: Path
) -> None:
    from deepagents import create_deep_agent
    from deepagents.backends.filesystem import FilesystemBackend

    gateway = Gateway(body)
    with httpx.Client(transport=httpx.MockTransport(gateway)) as client:
        backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        agent = create_deep_agent(model=_model(client), backend=backend)
        result = agent.invoke({"messages": _history(15)})

    assert result["messages"][-1].content == "done"
    assert gateway.summaries == 1
    refused, retried = gateway.with_tools
    assert len(retried["messages"]) < len(refused["messages"])
    assert "SUMMARY_OF_EARLIER_WORK" in json.dumps(retried["messages"])
    assert "earlier question 0" not in json.dumps(retried["messages"])
