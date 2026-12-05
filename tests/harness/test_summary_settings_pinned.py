"""The conversation library's three summary settings, pinned for both cases.

The builder's conversation is summarised by the summary step dcode
(deepagents-code 0.1.69) builds from deepagents 0.7.14's
``compute_summarization_defaults``. The factory passes no summary settings of
its own: the only lever is whether the model carries a window
(``profile["max_input_tokens"]``), which ``GUARDKIT_PLAYER_MODEL_LIMITS``
sets for the builder (5 December 2026). These tests pin what each case means,
so a library upgrade that moves any of the three settings fails here rather
than silently changing when the builder is summarised:

========================  =======================  ==========================
Setting                   No window known          Told a window W
========================  =======================  ==========================
When to summarise         at 170,000 tokens        at 85% of W
What a summary keeps      the last 6 messages      the newest 10% of W
When old file text is     from 20 messages;        from 85% of W;
cut                       newest 20 spared         newest 10% spared
========================  =======================  ==========================
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from langchain_openai import ChatOpenAI

WINDOW = 249_000


def _model(window: int | None) -> ChatOpenAI:
    model = ChatOpenAI(
        model="workhorse",
        base_url="http://localhost:4000/v1",
        api_key="synthetic-test",
        use_responses_api=False,
    )
    if window is not None:
        model.profile = {"max_input_tokens": window}
    return model


def test_the_library_defaults_with_no_window_known():
    from deepagents.middleware.summarization import compute_summarization_defaults

    assert "max_input_tokens" not in (_model(None).profile or {})
    assert compute_summarization_defaults(_model(None)) == {
        "trigger": ("tokens", 170000),
        "keep": ("messages", 6),
        "truncate_args_settings": {
            "trigger": ("messages", 20),
            "keep": ("messages", 20),
        },
    }


def test_the_library_defaults_when_told_a_window():
    from deepagents.middleware.summarization import compute_summarization_defaults

    assert compute_summarization_defaults(_model(WINDOW)) == {
        "trigger": ("fraction", 0.85),
        "keep": ("fraction", 0.10),
        "truncate_args_settings": {
            "trigger": ("fraction", 0.85),
            "keep": ("fraction", 0.10),
        },
    }


@pytest.mark.parametrize(
    ("window", "last_quiet", "summary_point", "cutoff", "truncation"),
    [
        # No window: 170,000 tokens; keep the last 6 of 10 messages (cut at 4).
        (None, 169_999, 170_000, 4, (("messages", 20), ("messages", 20))),
        # Told 249,000: 211,650 tokens; keep 24,900 tokens, which is four
        # messages of about 5,000 tokens (cut at 6).
        (WINDOW, 211_649, 211_650, 6, (("fraction", 0.85), ("fraction", 0.10))),
    ],
    ids=["no-window", "told-249000"],
)
def test_the_summary_step_dcode_builds(
    tmp_path: Path, window, last_quiet, summary_point, cutoff, truncation
):
    """The engine of the summary step the builder's graph carries, built the way
    ``create_cli_agent`` builds it."""
    if sys.version_info < (3, 12) or importlib.util.find_spec("deepagents_code") is None:
        pytest.skip("dcode requires Python 3.12+ and the required dependency")
    from deepagents.backends.filesystem import FilesystemBackend
    from deepagents_code.offload_middleware import _create_cli_compaction_middleware
    from langchain_core.messages import HumanMessage

    engine = _create_cli_compaction_middleware(
        _model(window), FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    )._summarization
    assert engine._should_summarize([], last_quiet) is False
    assert engine._should_summarize([], summary_point) is True
    # Each message is about 5,000 tokens (20,000 characters at four a token).
    messages = [HumanMessage(content="x" * 20_000, id=str(i)) for i in range(10)]
    assert engine._determine_cutoff_index(messages) == cutoff
    assert (engine._truncate_args_trigger, engine._truncate_args_keep) == truncation
    assert engine._max_arg_length == 2000


@pytest.mark.parametrize(
    ("window", "reply_limit", "budget"),
    [
        # No window: the rule is off.
        (None, None, None),
        # Told 249,000 with no reply limit: 95% of it, 236,550 tokens, well
        # above the 211,650-token summary point.
        (WINDOW, None, 236_550),
        # The test rig before 13 November: 131,072 less an 8,192 reply limit.
        (131_072, 8192, 116_326),
    ],
    ids=["no-window", "told-249000-no-reply-limit", "told-131072-reply-8192"],
)
def test_the_input_budget_a_told_window_switches_on(tmp_path: Path, window, reply_limit, budget):
    """A second rule switches on with a told window: past 95% of the window,
    less any reply limit, the library summarises at once and ends the call with
    an error if the conversation still does not fit."""
    if sys.version_info < (3, 12) or importlib.util.find_spec("deepagents_code") is None:
        pytest.skip("dcode requires Python 3.12+ and the required dependency")
    from types import SimpleNamespace

    from deepagents.backends.filesystem import FilesystemBackend
    from deepagents_code.offload_middleware import _create_cli_compaction_middleware

    model = _model(window)
    model.max_tokens = reply_limit
    engine = _create_cli_compaction_middleware(
        model, FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    )._summarization
    assert engine._input_budget(SimpleNamespace(model=model, model_settings={})) == budget
