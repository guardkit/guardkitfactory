"""Do not lose a review over one refused attachment (23 November 2026).

The end reviews of FEAT-D925 and FEAT-B15C (22 November 2026) each ended after
20 to 27 minutes because the model server refused one call: a picture the
reviewer had opened carried data it could not decode (ai-transition
docs/designs/end-review-refused-call-2026-11-23.md). The cause was fixed in
``backend_config.TruncatingBackend``; this layer keeps the review going if any
other attachment is ever refused.

When a model call is refused with HTTP 400 and the conversation holds an
attachment (a picture, audio, video or file block), the call is made once more
with every attachment replaced by one line of text naming the file, and every
later call of this agent leaves attachments out the same way. Any other
refusal, a refusal with no attachment, or a second refusal is raised as before.
Rich agreed the three-step plan on 23 November 2026: "yes please proceed with
all three steps".
"""

from __future__ import annotations

import logging
from typing import Any

from langchain.agents.middleware import AgentMiddleware

logger = logging.getLogger(__name__)

#: Content block types that carry an attachment rather than text.
ATTACHMENT_BLOCK_TYPES = frozenset(
    {"image", "audio", "video", "file", "image_url", "input_audio"}
)


def is_refused_request(exc: BaseException) -> bool:
    """True for the model server's 400 refusal of a request."""
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status == 400


def _without_attachments(message: Any) -> tuple[Any, int]:
    """``message`` with each attachment block replaced by one text line, and how many."""
    content = getattr(message, "content", None)
    if not isinstance(content, list):
        return message, 0
    kept: list[Any] = []
    replaced = 0
    name = (getattr(message, "additional_kwargs", None) or {}).get("read_file_path")
    for block in content:
        if isinstance(block, dict) and block.get("type") in ATTACHMENT_BLOCK_TYPES:
            replaced += 1
            what = name or "an attachment"
            kept.append(
                {
                    "type": "text",
                    "text": f"[{what} is not shown: the model server refused it as an attachment]",
                }
            )
        else:
            kept.append(block)
    if not replaced:
        return message, 0
    return message.model_copy(update={"content": kept}), replaced


def strip_attachments(messages: list[Any]) -> tuple[list[Any], int]:
    """The conversation with every attachment replaced by text, and how many were replaced."""
    out: list[Any] = []
    total = 0
    for message in messages:
        new, count = _without_attachments(message)
        out.append(new)
        total += count
    return out, total


class RefusedAttachmentMiddleware(AgentMiddleware):
    """Retry a refused model call once without its attachments; see the module docstring."""

    def __init__(self) -> None:
        super().__init__()
        #: Set after the first refusal: later calls leave attachments out.
        self.leave_out = False

    def _prepared(self, request: Any) -> Any:
        if not self.leave_out:
            return request
        messages, count = strip_attachments(list(request.messages))
        return request.override(messages=messages) if count else request

    def _retry(self, request: Any, exc: BaseException) -> Any | None:
        """The request to send again, or ``None`` when the refusal is raised as it is."""
        if self.leave_out or not is_refused_request(exc):
            return None
        messages, count = strip_attachments(list(request.messages))
        if not count:
            return None
        self.leave_out = True
        logger.warning(
            "A model call was refused (%s); sending it again once with %d attachment(s) "
            "replaced by text, and leaving attachments out of later calls",
            str(exc)[:300],
            count,
        )
        return request.override(messages=messages)

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        request = self._prepared(request)
        try:
            return handler(request)
        except Exception as exc:
            again = self._retry(request, exc)
            if again is None:
                raise
            return handler(again)

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        request = self._prepared(request)
        try:
            return await handler(request)
        except Exception as exc:
            again = self._retry(request, exc)
            if again is None:
                raise
            return await handler(again)
