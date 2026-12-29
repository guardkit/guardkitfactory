"""Keep a reviewer's first message through a shortened conversation (28 December 2026).

When a conversation grows past its limit, deepagents' summarisation middleware
sends the model a summary in place of the older messages, and the first message
(the review brief, with every instruction the review was given) goes with them.
In the end-review replays of 27 December 2026 the summary did not carry those
instructions forward, and the reviewer went on without them (ai-transition
docs/designs/reviewer-keeps-its-brief-2026-12-28.md).

The stored conversation still holds the first message: the summarisation
middleware only changes what is sent. So before each model call this layer
looks for the conversation's first stored message among the messages about to
be sent; when it is missing, it is put back at the front, before the summary,
and one line is logged. A conversation that has not been shortened is sent
unchanged. The summary call itself does not pass through this layer, so a
summary is still written from the shortened conversation alone.

It must sit inside the summarisation middleware (later in the list), so that
it sees the shortened request: a middleware with a name of its own given to
``create_deep_agent`` lands after the library's own stack, which holds it.

No limit is put on the first message's size: it was sent in full on the
conversation's first call, so it already fits the model's window, and after a
shortening each call carries it once more, which brings the next shortening
that much sooner.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from langchain.agents.middleware import AgentMiddleware

logger = logging.getLogger(__name__)


def _stored_messages(request: Any) -> list[Any]:
    state = getattr(request, "state", None)
    if isinstance(state, Mapping):
        stored = state.get("messages")
    else:
        stored = getattr(state, "messages", None)
    return list(stored or [])


def _same(message: Any, first: Any) -> bool:
    if message is first:
        return True
    first_id = getattr(first, "id", None)
    if first_id is not None and getattr(message, "id", None) == first_id:
        return True
    return bool(message == first)


def _text_length(message: Any) -> int:
    content = getattr(message, "content", "")
    return len(content) if isinstance(content, str) else len(str(content))


class KeepFirstMessageMiddleware(AgentMiddleware):
    """Put the first stored message back in front of a shortened request (module docstring)."""

    def __init__(self) -> None:
        super().__init__()
        #: How many model calls had the first message put back.
        self.restored = 0

    def _with_first(self, request: Any) -> Any:
        stored = _stored_messages(request)
        if not stored:
            return request
        first = stored[0]
        sent = list(request.messages)
        if any(_same(message, first) for message in sent):
            return request
        self.restored += 1
        logger.info(
            "The conversation was shortened: its first message (%d characters) is put "
            "back at the front of this model call (%d so far in this graph)",
            _text_length(first),
            self.restored,
        )
        return request.override(messages=[first, *sent])

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        return handler(self._with_first(request))

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        return await handler(self._with_first(request))
