"""The end review knows how long it has, and a late command cannot take its answer's time.

24 November 2026 (ai-transition docs/designs/end-review-time-2026-11-24.md, arm 2,
"tools-match"). GuardKit's end review stops using tools a few minutes before
its time limit and then writes its answer (``ToolLoopGuardMiddleware``), but:

* it was never told how much time was left, so the clock stopped its tool use
  in 4 of 6 replay runs and 12 of 76 live rounds, mid-way through its work;
* the cut-off is checked only before a model call. In the replay run that
  timed out on 23 November (FEFoNnc), a five-minute command started just after
  the cut-off; the answering call then needed about four and a half minutes
  and hit the hard limit, so the round's answer was lost.

For a harness built with ``review_clock=True`` (GuardKit asks for it for the
end review only, never for the builder), :class:`ReviewClockMiddleware`:

* in the last :data:`NOTE_FROM_SECONDS` before its tool use stops, ends every
  tool result the agent gets with the minutes left (25 November 2026, arm 2b:
  a note on every result from the start made the reviewer finish early and
  find fewer faults in the arm 2 replay);
* limits a command (deepagents' ``execute`` tool) to the time left before tool
  use stops, when that is shorter than the command's own limit, so a command
  started near the cut-off ends by the cut-off. A command asked for once that
  time has passed is not run, and the agent is told to write its answer. Each
  time the limit acts, a warning is logged naming the command, and the details
  are on the log record's ``review_clock`` attribute and in
  :attr:`ReviewClockMiddleware.limited`.

Nothing here names a language, tool or project: it reads only the clock and
the ``execute`` tool's own ``command`` and ``timeout`` arguments.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import ToolMessage

logger = logging.getLogger(__name__)

#: deepagents' command tool.
EXECUTE_TOOL = "execute"
#: Tool results carry the time note only from this many seconds before tool use stops.
NOTE_FROM_SECONDS = 600
#: How much of a command the log line and the record keep.
_COMMAND_CHARS = 300


def time_note(seconds_left: float) -> str:
    """The plain line added to the end of a tool result; empty before the last
    :data:`NOTE_FROM_SECONDS`."""
    if seconds_left > NOTE_FROM_SECONDS:
        return ""
    if seconds_left <= 0:
        return "[Time: your tool use has stopped. Write your answer now from what you have found.]"
    if seconds_left < 60:
        return (
            "[Time: less than a minute left before your tool use stops. "
            "Write your answer next.]"
        )
    minutes = int(seconds_left // 60)
    unit = "minute" if minutes == 1 else "minutes"
    return f"[Time: about {minutes} {unit} left before your tool use stops.]"


def _with_note(result: Any, note: str) -> Any:
    """``result`` with ``note`` at the end of its text, when it is a tool message."""
    if not note or not isinstance(result, ToolMessage):
        return result  # e.g. a Command from the todo list or the helper
    content = result.content
    if isinstance(content, str):
        updated: Any = f"{content}\n\n{note}" if content else note
    elif isinstance(content, list):
        updated = [*content, {"type": "text", "text": note}]
    else:
        return result
    return result.model_copy(update={"content": updated})


class ReviewClockMiddleware(AgentMiddleware):
    """Tell the agent the time left after each tool result near the end, and stop a late
    command from running past the cut-off; see the module docstring.

    ``deadline`` is the ``time.monotonic()`` value at which tool use stops (the
    same one ``ToolLoopGuardMiddleware`` is given). ``command_seconds`` is a
    command's own limit when the call does not give one (the backend's).
    """

    def __init__(self, deadline: float, *, command_seconds: int) -> None:
        super().__init__()
        self.deadline = deadline
        self.command_seconds = command_seconds
        #: Each time the command limit acted: what it did and to which command.
        self.limited: list[dict[str, Any]] = []

    def _seconds_left(self) -> float:
        return self.deadline - time.monotonic()

    def _record(self, action: str, command: str, own: int, given: int) -> None:
        row = {
            "at": round(time.time(), 1),
            "action": action,
            "own_limit_seconds": own,
            "given_seconds": given,
            "command": command[:_COMMAND_CHARS],
        }
        self.limited.append(row)
        if action == "not run":
            logger.warning(
                "The end review asked for a command after its tool use stopped; "
                "it was not run. The command: %s",
                row["command"],
                extra={"review_clock": row},
            )
        else:
            logger.warning(
                "The end review's command was limited to %d seconds, the time left "
                "before its tool use stops (its own limit was %d seconds). The command: %s",
                given,
                own,
                row["command"],
                extra={"review_clock": row},
            )

    def _limited(self, request: Any) -> tuple[Any, ToolMessage | None]:
        """The request to run (its timeout cut to the time left), or the answer
        for a command asked for after tool use stopped."""
        call = request.tool_call
        if call.get("name") != EXECUTE_TOOL:
            return request, None
        args = dict(call.get("args") or {})
        asked = args.get("timeout")
        own = asked if isinstance(asked, int) and asked > 0 else self.command_seconds
        left = int(self._seconds_left())
        command = str(args.get("command") or "")
        if left < 1:
            self._record("not run", command, own, 0)
            return request, ToolMessage(
                content=(
                    "Not run: your time for tool use is over. Write your answer now "
                    "from what you have found."
                ),
                name=EXECUTE_TOOL,
                tool_call_id=str(call.get("id") or ""),
                status="error",
            )
        if own <= left:
            return request, None
        self._record("limited", command, own, left)
        return request.override(tool_call={**call, "args": {**args, "timeout": left}}), None

    def wrap_tool_call(self, request: Any, handler: Any) -> Any:
        request, refused = self._limited(request)
        if refused is not None:
            return refused
        return _with_note(handler(request), time_note(self._seconds_left()))

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        request, refused = self._limited(request)
        if refused is not None:
            return refused
        return _with_note(await handler(request), time_note(self._seconds_left()))
