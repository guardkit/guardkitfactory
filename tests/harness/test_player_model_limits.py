"""Bounded Player limits: the local-model fence, the setting read as far as it can be, and
dcode HTTP parity."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from guardkit.orchestrator.harness import ResultMessageEvent
from langchain_openai import ChatOpenAI

from guardkitfactory.harness import model_config
from guardkitfactory.harness.langgraph_harness import LangGraphHarness, LangGraphHarnessError
from guardkitfactory.harness.player_config import build_player_config

from .test_player_skills_graph import _backend, _collect, _scaffold

LIMITS = {"model": "openai:workhorse", "context_tokens": 131072, "output_tokens": 8192}
THINKING_OFF_LIMITS = {**LIMITS, "enable_thinking": False}
# The value planned for release on 5 December 2026: the model's window, less room
# for the longest reply seen, and no reply limit.
WINDOW_NO_REPLY_LIMIT = {"context_tokens": 249000, "output_tokens": None}
ENV = "GUARDKIT_PLAYER_MODEL_LIMITS"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:4000/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test")
    monkeypatch.setenv("DEEPAGENTS_CODE_OFFLINE", "1")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "false")
    monkeypatch.setenv("LANGSMITH_TRACING", "false")

    def deny(*args, **kwargs):
        raise AssertionError("real network forbidden")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "create_connection", deny)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "null",
        "[]",
        "true",
        "{}",
        '{"model":"openai:workhorse"}',
        json.dumps({**LIMITS, "unknown": 1}),
        json.dumps({**LIMITS, "model": "openai:other"}),
        '{"model":"openai:other",' + json.dumps(LIMITS)[1:],
        json.dumps({**THINKING_OFF_LIMITS, "model": "openai:other"}),
        (
            '{"model":"openai:workhorse","context_tokens":131072,'
            '"output_tokens":8192,"enable_thinking":false,"enable_thinking":false}'
        ),
        *[
            json.dumps({**LIMITS, "enable_thinking": value})
            for value in (True, None, 0, 1, "false", [], {})
        ],
        *[
            json.dumps({**LIMITS, key: value})
            for key in ("context_tokens", "output_tokens")
            for value in (True, False, 0, -1, 131072.0, 8192.0, "8192", None)
            # A null reply limit is readable: it means no reply limit.
            if not (key == "output_tokens" and value is None)
        ],
    ],
)
def test_a_malformed_carrier_still_applies_the_limits(monkeypatch, raw):
    # The setting is read as far as it can be; the standard limits fill in.
    monkeypatch.setenv(ENV, raw)
    result = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")
    assert isinstance(result, ChatOpenAI)
    assert result.model_name == "workhorse"
    assert type(result.max_tokens) is int and result.max_tokens > 0
    assert result.profile["max_input_tokens"] > 0


def test_other_numbers_from_the_carrier_are_used(monkeypatch):
    monkeypatch.setenv(
        ENV, json.dumps({**LIMITS, "context_tokens": 65536, "output_tokens": 4096})
    )
    result = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")
    assert result.max_tokens == 4096
    assert result.profile["max_input_tokens"] == 65536


def test_a_null_reply_limit_sends_none_and_keeps_the_window(monkeypatch, caplog):
    # 5 December 2026: the setting can carry the model's window alone.
    monkeypatch.setenv(ENV, json.dumps(WINDOW_NO_REPLY_LIMIT))
    with caplog.at_level("WARNING", logger=model_config.logger.name):
        result = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")
    assert isinstance(result, ChatOpenAI)
    assert result.max_tokens is None
    assert result.profile["max_input_tokens"] == 249000
    assert not caplog.records


def test_a_null_reply_limit_replaces_a_reply_limit_the_model_was_built_with(monkeypatch):
    monkeypatch.setenv(ENV, json.dumps(WINDOW_NO_REPLY_LIMIT))
    model = ChatOpenAI(
        model="workhorse",
        base_url="http://localhost:4000/v1",
        use_responses_api=False,
        max_tokens=1234,
    )
    with patch.object(model_config, "_resolve_model_for_transport", return_value=model):
        result = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")
    assert result.max_tokens is None
    assert result.profile["max_input_tokens"] == 249000


@pytest.mark.parametrize(
    ("raw", "named", "window"),
    [
        # A value a settings-file loader spoiled arrives empty; the warning says so.
        ("", ["the setting is empty or is not a JSON object"], 131072),
        ("not-json", ["not a JSON object"], 131072),
        ("null", ["not a JSON object"], 131072),
        ("[]", ["not a JSON object"], 131072),
        (json.dumps({**LIMITS, "context_tokens": "249000"}), ["context_tokens"], 131072),
        (json.dumps({**LIMITS, "context_tokens": None}), ["context_tokens"], 131072),
        (
            json.dumps({**LIMITS, "context_tokens": 65536, "output_tokens": -1}),
            ["output_tokens"],
            65536,
        ),
        (
            json.dumps({"context_tokens": 0, "output_tokens": 8192.0}),
            ["context_tokens", "output_tokens"],
            131072,
        ),
    ],
)
def test_an_unreadable_setting_logs_one_warning(monkeypatch, caplog, raw, named, window):
    # Before 5 December 2026 an unreadable value silently meant the standard
    # 131,072-token window and 8,192-token reply limit.
    monkeypatch.setenv(ENV, raw)
    with caplog.at_level("WARNING", logger=model_config.logger.name):
        result = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert message.startswith("GUARDKIT_PLAYER_MODEL_LIMITS: ")
    assert all(part in message for part in named)
    assert result.profile["max_input_tokens"] == window
    assert result.max_tokens == 8192


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps(LIMITS),
        json.dumps(WINDOW_NO_REPLY_LIMIT),
        "{}",
        '{"model":"openai:workhorse"}',
    ],
)
def test_a_readable_setting_logs_nothing(monkeypatch, caplog, raw):
    # Missing sizes are the documented fall-back, not an unreadable value.
    monkeypatch.setenv(ENV, raw)
    with caplog.at_level("WARNING", logger=model_config.logger.name):
        LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")
    assert not caplog.records


@pytest.mark.parametrize("role", ["coach", "specialist"])
def test_other_roles_keep_no_window_and_no_reply_limit_with_the_setting_present(
    monkeypatch, role
):
    # The end review and the per-task reviewer run in the coach's role; only the
    # builder reads the setting, so they keep the library's 170,000-token
    # summary point (no window known) and send no reply limit.
    monkeypatch.setenv(ENV, json.dumps(WINDOW_NO_REPLY_LIMIT))
    result = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke(role)
    assert isinstance(result, ChatOpenAI)
    assert "max_input_tokens" not in (result.profile or {})
    assert result.max_tokens is None


@pytest.mark.parametrize(
    "model", [None, object(), "workhorse", "anthropic:workhorse", "openai:", "openai:a b"]
)
def test_unsupported_models_cannot_fall_back(monkeypatch, model):
    monkeypatch.setenv(
        ENV, json.dumps({**LIMITS, "model": model if isinstance(model, str) else LIMITS["model"]})
    )
    with patch.object(model_config, "_resolve_model_for_transport") as construct:
        with pytest.raises(LangGraphHarnessError):
            LangGraphHarness(model)._resolve_model_for_invoke("player")
    construct.assert_not_called()


def test_prebuilt_refused(monkeypatch):
    monkeypatch.setenv(ENV, json.dumps(LIMITS))
    model = ChatOpenAI(
        model="workhorse", base_url="http://localhost:4000/v1", use_responses_api=False
    )
    with pytest.raises(LangGraphHarnessError):
        LangGraphHarness(model)._resolve_model_for_invoke("player")


@pytest.mark.parametrize(
    "endpoint",
    [
        "",
        "localhost:4000/v1",
        "ftp://localhost/v1",
        "https://api.openai.com/v1",
        "https://openrouter.ai/v1",
        "https://api.deepseek.com/v1",
        "https://user:pass@localhost/v1",
        "http://localhost/v1?q=x",
        "http://localhost/v1#x",
        "http://localhost/v1?",
        "http://localhost/v1#",
        "http://localhost:bad/v1",
        "http://localhost:99999/v1",
        " http://localhost/v1",
        "http://local\nhost/v1",
    ],
)
def test_endpoint_refusal_ignores_frontier_escape(monkeypatch, endpoint):
    monkeypatch.setenv(ENV, json.dumps(LIMITS))
    monkeypatch.setenv("OPENAI_BASE_URL", endpoint)
    monkeypatch.setenv("GUARDKIT_ALLOW_FRONTIER", "1")
    with patch.object(model_config, "_resolve_model_for_transport") as construct:
        with pytest.raises(LangGraphHarnessError):
            LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")
    construct.assert_not_called()


@pytest.mark.parametrize("role", ["coach", "specialist", None])
def test_malformed_other_roles_follow_accepted_path(monkeypatch, role):
    monkeypatch.setenv(ENV, "not-json")
    sentinel = object()
    with patch(
        "guardkitfactory.harness.langgraph_harness.resolve_autobuild_model", return_value=sentinel
    ) as resolve:
        assert LangGraphHarness("openai:workhorse")._resolve_model_for_invoke(role) is sentinel
    resolve.assert_called_once_with("openai:workhorse", role=role)


@pytest.mark.parametrize(
    "raw", [json.dumps(THINKING_OFF_LIMITS), json.dumps(WINDOW_NO_REPLY_LIMIT), "not-json"]
)
@pytest.mark.parametrize("route", ["coach", "specialist", "synthesis"])
def test_actual_nonplayer_requests_ignore_carrier(monkeypatch, tmp_path, raw, route):
    from .test_dcode_harness import response

    monkeypatch.setenv(ENV, raw)
    monkeypatch.delenv("GUARDKIT_COACH_SYNTHESIS_DISABLE_THINKING", raising=False)
    repo = _scaffold(tmp_path)
    requests, clients = [], []

    def exchange(request):
        body = json.loads(request.content)
        requests.append(body)
        return response(body, text=f"{route} complete")

    transport = httpx.MockTransport(exchange)

    def sync_builder(*args, **kwargs):
        client = httpx.Client(transport=transport)
        clients.append(client)
        return client

    def async_builder(*args, **kwargs):
        client = httpx.AsyncClient(transport=transport)
        clients.append(client)
        return client

    harness = LangGraphHarness(
        "openai:coach" if route == "synthesis" else "openai:gemma4:31b",
        backend=_backend(repo),
    )

    async def collect():
        if route == "synthesis":
            return [
                event
                async for event in harness.invoke_synthesis(
                    "Return the verdict.",
                    "coach",
                    grammar='root ::= "ok"',
                    cwd=repo,
                    timeout_seconds=20,
                )
            ]
        return [
            event
            async for event in harness.invoke(
                "Complete the task.",
                route,
                [],
                repo,
                timeout_seconds=20,
            )
        ]

    with (
        patch(
            "langchain_openai.chat_models._client_utils._build_sync_httpx_client",
            side_effect=sync_builder,
        ),
        patch(
            "langchain_openai.chat_models._client_utils._build_async_httpx_client",
            side_effect=async_builder,
        ),
    ):
        events = asyncio.run(collect())

    assert any(isinstance(event, ResultMessageEvent) for event in events)
    assert len(requests) == 1
    body = requests[0]
    assert "chat_template_kwargs" not in body
    assert not {"reasoning", "reasoning_effort", "reasoning_budget"}.intersection(body)
    if route == "synthesis":
        assert body["model"] == "coach"
        assert body["temperature"] == 0
        assert body["max_completion_tokens"] == 16384
        assert body["grammar"] == 'root ::= "ok"'
        assert "tools" not in body
    elif route == "coach":
        assert body["model"] == "gemma4:31b"
        assert body["max_completion_tokens"] == 16384
        assert "tools" in body
    else:
        assert body["model"] == "gemma4:31b"
        assert "max_completion_tokens" not in body
        assert "tools" in body
    assert len(clients) == 2 and all(client.is_closed for client in clients)



def test_absent_carrier_retains_baseline():
    with patch(
        "guardkitfactory.harness.langgraph_harness.resolve_autobuild_model", return_value="baseline"
    ) as resolve:
        assert (
            LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player") == "baseline"
        )
    resolve.assert_called_once_with("openai:workhorse", role="player")
    assert "workhorse" not in model_config.MODEL_CONTEXT_WINDOWS


@pytest.mark.parametrize(
    "changes",
    [
        {"model_name": "other"},
        {"openai_api_base": "http://other/v1"},
        {"use_responses_api": True},
    ],
)
def test_a_resolved_model_that_is_not_the_local_client_is_refused(monkeypatch, changes):
    monkeypatch.setenv(ENV, json.dumps(LIMITS))
    model = ChatOpenAI(
        model="workhorse", base_url="http://localhost:4000/v1", use_responses_api=False
    )
    for key, value in changes.items():
        setattr(model, key, value)
    with patch.object(model_config, "_resolve_model_for_transport", return_value=model):
        with pytest.raises(LangGraphHarnessError):
            LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")


@pytest.mark.parametrize(
    "changes",
    [
        {"profile": {"max_input_tokens": 64000}},
        {"profile": {"max_output_tokens": 1234}},
        {"max_tokens": 1234},
        {"extra_body": {"max_completion_tokens": 1234}},
    ],
)
def test_conflicting_model_settings_are_replaced_by_the_limits(monkeypatch, changes):
    monkeypatch.setenv(ENV, json.dumps(LIMITS))
    model = ChatOpenAI(
        model="workhorse", base_url="http://localhost:4000/v1", use_responses_api=False
    )
    for key, value in changes.items():
        setattr(model, key, value)
    with patch.object(model_config, "_resolve_model_for_transport", return_value=model):
        result = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")
    assert result.max_tokens == 8192
    assert result.profile["max_input_tokens"] == 131072


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        ("model_kwargs", {"reasoning": {"effort": "none"}}),
        ("model_kwargs", {"reasoning_effort": "none"}),
        ("model_kwargs", {"reasoning_budget": 0}),
        ("model_kwargs", {"chat_template": "custom"}),
        ("model_kwargs", {"enable_thinking": False}),
        ("model_kwargs", {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}),
        ("model_kwargs", {"chat_template_kwargs": {"enable_thinking": False}}),
        ("extra_body", {"enable_thinking": False}),
        ("extra_body", []),
        ("extra_body", ""),
        ("extra_body", {"enable_reasoning": False}),
        ("extra_body", {"reasoning": {"effort": "none"}}),
        ("extra_body", {"reasoning_effort": "none"}),
        ("extra_body", {"reasoning_budget": 0}),
        ("extra_body", {"template": "custom"}),
        ("extra_body", {"chat_template_kwargs": []}),
        ("extra_body", {"chat_template_kwargs": {"enable_thinking": True}}),
        ("extra_body", {"chat_template_kwargs": {"enable_thinking": 0}}),
        ("extra_body", {"chat_template_kwargs": {"thinking": False}}),
        ("extra_body", {"chat_template_kwargs": {"enable_reasoning": False}}),
    ],
)
def test_other_thinking_controls_still_get_the_limits(monkeypatch, attribute, value):
    monkeypatch.setenv(ENV, json.dumps(THINKING_OFF_LIMITS))
    model = ChatOpenAI(
        model="workhorse", base_url="http://localhost:4000/v1", use_responses_api=False
    )
    setattr(model, attribute, value)
    with patch.object(model_config, "_resolve_model_for_transport", return_value=model):
        result = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")
    assert result.max_tokens == 8192
    assert result.extra_body["chat_template_kwargs"]["enable_thinking"] is False


def test_thinking_setting_preserves_unrelated_extra_body_with_copy_isolation(monkeypatch):
    monkeypatch.setenv(ENV, json.dumps(THINKING_OFF_LIMITS))
    model = ChatOpenAI(
        model="workhorse",
        base_url="http://localhost:4000/v1",
        use_responses_api=False,
        extra_body={
            "metadata": {"fixture": "preserved"},
            "chat_template_kwargs": {"add_generation_prompt": True},
        },
    )
    original_extra_body = model.extra_body
    original_template_kwargs = original_extra_body["chat_template_kwargs"]
    with patch.object(model_config, "_resolve_model_for_transport", return_value=model):
        result = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")
    assert result.extra_body == {
        "metadata": {"fixture": "preserved"},
        "chat_template_kwargs": {
            "add_generation_prompt": True,
            "enable_thinking": False,
        },
    }
    assert result.extra_body is not original_extra_body
    assert result.extra_body["chat_template_kwargs"] is not original_template_kwargs
    assert original_template_kwargs == {"add_generation_prompt": True}


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ({**LIMITS, "thinking_token_budget": 4096}, {"thinking_token_budget": 4096}),
        ({**THINKING_OFF_LIMITS, "thinking_token_budget": 4096},
         {"chat_template_kwargs": {"enable_thinking": False}}),
        ({**LIMITS, "thinking_token_budget": 0}, None),
        ({**LIMITS, "thinking_token_budget": "4096"}, None),
        ({**LIMITS, "thinking_token_budget": True}, None),
    ],
)
def test_a_thinking_budget_reaches_the_request_only_when_thinking_is_on(
    monkeypatch, setting, expected
):
    """29 October 2026: the builder can be given a thinking budget to measure
    against unlimited thinking; thinking off wins, and an unusable value is
    ignored like the setting's other values."""
    monkeypatch.setenv(ENV, json.dumps(setting))
    model = ChatOpenAI(
        model="workhorse", base_url="http://localhost:4000/v1", use_responses_api=False
    )
    with patch.object(model_config, "_resolve_model_for_transport", return_value=model):
        result = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")
    assert result.extra_body == expected
    assert result.max_tokens == 8192


def test_the_models_own_profile_is_kept(monkeypatch):
    monkeypatch.setenv(ENV, json.dumps(LIMITS))
    model = ChatOpenAI(
        model="workhorse",
        base_url="http://localhost:4000/v1",
        use_responses_api=False,
        profile={"tool_calling": True},
    )
    with patch.object(model_config, "_resolve_model_for_transport", return_value=model):
        result = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")
        assert result.profile == {"tool_calling": True, "max_input_tokens": 131072}
        assert result.max_tokens == 8192


@pytest.mark.parametrize(
    ("setting", "reply_limit"),
    [(LIMITS, 8192), (THINKING_OFF_LIMITS, 8192), ({**LIMITS, "output_tokens": None}, None)],
    ids=["legacy", "thinking-off", "no-reply-limit"],
)
def test_actual_dcode_graph_main_subagent_compaction_limits(
    monkeypatch, tmp_path: Path, setting: dict, reply_limit: int | None
):
    if sys.version_info < (3, 12) or importlib.util.find_spec("deepagents_code") is None:
        pytest.skip("dcode requires Python 3.12+ and the required dependency")
    from deepagents_code.agent import create_cli_agent

    from .test_dcode_harness import response as wire_response
    from .test_dcode_harness import selected_skill_calls

    thinking_off = setting.get("enable_thinking") is False
    monkeypatch.setenv(ENV, json.dumps(setting))
    repo = _scaffold(tmp_path)
    (repo / "long.txt").write_text("HISTORY_SENTINEL " * 2500)
    selected = build_player_config(
        cwd=repo,
        dcode_home=os.environ["DEEPAGENTS_HOME"],
        skills=["skills"],
        memory=["AGENTS.md"],
        repository_instructions=["AGENTS.md"],
    )
    requests, models, clients, summaries = [], [], [], []
    main_calls = 0
    tool_requests = 0

    def response(body, **kwargs):
        kwargs.setdefault("index", len(requests))
        return wire_response(body, **kwargs)

    def exchange(request):
        nonlocal main_calls, tool_requests
        body = json.loads(request.content)
        requests.append(body)
        assert request.url == "http://localhost:4000/v1/chat/completions"
        if not body.get("tools"):
            summaries.append(body)
            return response(body, text="SUMMARY_SENTINEL retained", index=len(requests))
        tool_requests += 1
        if tool_requests <= 2:
            return response(
                body,
                call=selected_skill_calls(repo)[tool_requests - 1],
            )
        if tool_requests == 3:
            return response(
                body,
                call=(
                    "task",
                    {"subagent_type": "general-purpose", "description": "NESTED_SENTINEL"},
                ),
            )
        if tool_requests == 4:
            return response(body, text="NESTED_SENTINEL completed")
        main_calls += 1
        if main_calls <= 9:
            return response(
                body,
                call=("read_file", {"file_path": str(repo / "long.txt"), "limit": 1000}),
                tokens=65000,
            )
        if main_calls == 10:
            return response(body, call=("compact_conversation", {}), tokens=65000)
        return response(body, text="Player complete")

    transport = httpx.MockTransport(exchange)

    def sync_builder(*args, **kwargs):
        client = httpx.Client(transport=transport)
        clients.append(client)
        return client

    def async_builder(*args, **kwargs):
        client = httpx.AsyncClient(transport=transport)
        clients.append(client)
        return client

    def dcode_graph(*args, **kwargs):
        models.append(kwargs["model"])
        assert kwargs["cli_max_retries"] == 0
        return create_cli_agent(*args, **kwargs)

    harness = LangGraphHarness(
        "openai:workhorse",
        backend=_backend(repo),
        player_config=selected,
        recursion_limit=200,
    )
    with (
        patch(
            "langchain_openai.chat_models._client_utils._build_sync_httpx_client",
            side_effect=sync_builder,
        ),
        patch(
            "langchain_openai.chat_models._client_utils._build_async_httpx_client",
            side_effect=async_builder,
        ),
        patch("deepagents_code.agent.create_cli_agent", side_effect=dcode_graph),
    ):
        events = asyncio.run(_collect(harness, repo))
    assert any(isinstance(e, ResultMessageEvent) for e in events)
    assert summaries and len(requests) > 4
    assert any(
        "NESTED_SENTINEL" in str(body["messages"])
        for body in requests
        if body.get("tools")
    )
    assert any("SUMMARY_SENTINEL" in str(body["messages"]) for body in requests)
    for body in requests:
        assert body["model"] == "workhorse"
        if reply_limit is None:
            # The main, nested and summary requests all go without a reply limit.
            assert not {"max_completion_tokens", "max_tokens"}.intersection(body)
        else:
            assert body["max_completion_tokens"] == reply_limit
        assert not {
            "temperature", "top_p", "reasoning", "reasoning_effort", "extra_body"
        }.intersection(body)
        if thinking_off:
            assert body["chat_template_kwargs"] == {"enable_thinking": False}
        else:
            assert "chat_template_kwargs" not in body
    assert models[0].profile["max_input_tokens"] == 131072
    assert models[0].root_async_client.max_retries == 2
    assert models[0]._deepagents_model_retries == 0
    assert len(clients) == 2 and all(client.is_closed for client in clients)
    assert harness._ainvoke_task is None


def test_told_249000_the_real_summary_step_runs_at_211650_and_keeps_24900(
    monkeypatch, tmp_path: Path
):
    """5 December 2026: told the window, the builder's conversation is summarised
    at 85% of it (211,650 tokens), not at the library's 170,000-token fall-back,
    and a summary keeps the newest 10% of it (24,900 tokens), not the last six
    messages. Driven through the real dcode graph; the summary point is tested
    against the size each reply reports."""
    if sys.version_info < (3, 12) or importlib.util.find_spec("deepagents_code") is None:
        pytest.skip("dcode requires Python 3.12+ and the required dependency")
    import deepagents_code.agent as dcode_agent
    from langchain_core.messages import HumanMessage

    from .test_dcode_harness import response

    monkeypatch.setenv(ENV, json.dumps(WINDOW_NO_REPLY_LIMIT))
    repo = _scaffold(tmp_path)
    # About 15,000 tokens of tool output per read: two are more than a summary
    # keeps, one is less.
    (repo / "long.txt").write_text("HISTORY_SENTINEL " * 3500)
    selected = build_player_config(
        cwd=repo,
        dcode_home=os.environ["DEEPAGENTS_HOME"],
        skills=["skills"],
        memory=["AGENTS.md"],
        repository_instructions=["AGENTS.md"],
    )
    read_long = ("read_file", {"file_path": str(repo / "long.txt"), "limit": 1000})
    read_small = ("read_file", {"file_path": str(repo / "valid.py"), "limit": 1000})
    # Each builder step's call and the prompt size its reply reports; the
    # reported total adds 10 reply tokens: 211,639 is under the summary point,
    # 211,650 is on it.
    steps = [(read_long, 1_000), (read_long, 1_000), (read_long, 211_629), (read_small, 211_640)]
    kinds: list[str] = []
    requests, clients, engines = [], [], []

    def exchange(request):
        body = json.loads(request.content)
        requests.append(body)
        assert body["model"] == "workhorse"
        assert not {"max_completion_tokens", "max_tokens"}.intersection(body)
        if not body.get("tools"):
            kinds.append("summary")
            return response(body, text="SUMMARY_SENTINEL retained", index=len(requests))
        kinds.append("builder")
        step = kinds.count("builder")
        if step <= len(steps):
            call, tokens = steps[step - 1]
            return response(body, call=call, tokens=tokens, index=len(requests))
        return response(body, text="Player complete", index=len(requests))

    transport = httpx.MockTransport(exchange)

    def sync_builder(*args, **kwargs):
        client = httpx.Client(transport=transport)
        clients.append(client)
        return client

    def async_builder(*args, **kwargs):
        client = httpx.AsyncClient(transport=transport)
        clients.append(client)
        return client

    real_compaction = dcode_agent._create_cli_compaction_middleware

    def compaction(*args, **kwargs):
        # The summary step dcode puts in the builder's graph.
        middleware = real_compaction(*args, **kwargs)
        engines.append(middleware._summarization)
        return middleware

    harness = LangGraphHarness(
        "openai:workhorse",
        backend=_backend(repo),
        player_config=selected,
        recursion_limit=200,
    )
    with (
        patch(
            "langchain_openai.chat_models._client_utils._build_sync_httpx_client",
            side_effect=sync_builder,
        ),
        patch(
            "langchain_openai.chat_models._client_utils._build_async_httpx_client",
            side_effect=async_builder,
        ),
        patch("deepagents_code.agent._create_cli_compaction_middleware", side_effect=compaction),
    ):
        events = asyncio.run(_collect(harness, repo))
    assert any(isinstance(e, ResultMessageEvent) for e in events)
    # No summary after the reply that reported 211,639 tokens; one straight
    # after the reply that reported 211,650.
    assert kinds == ["builder"] * 4 + ["summary", "builder"]
    after = requests[-1]["messages"]
    assert "SUMMARY_SENTINEL" in str(after)
    # The newest 24,900 tokens hold the last long read and not the one before;
    # the last six messages would have held both.
    kept_reads = [
        message
        for message in after
        if message.get("role") == "tool" and "HISTORY_SENTINEL" in str(message.get("content"))
    ]
    assert len(kept_reads) == 1
    assert len(engines) == 1
    engine = engines[0]
    assert engine._get_profile_limits() == 249000
    # Messages of about 5,000 tokens each: four fit in 24,900 tokens, five do not.
    messages = [HumanMessage(content="x" * 20_000, id=str(i)) for i in range(10)]
    assert engine._determine_cutoff_index(messages) == 6
    assert len(clients) == 2 and all(client.is_closed for client in clients)
    assert harness._ainvoke_task is None


@pytest.mark.parametrize("outcome", ["provider_error", "cancel", "empty_terminal"])
def test_dcode_failure_and_cancellation_cleanup(monkeypatch, tmp_path, outcome):
    if sys.version_info < (3, 12) or importlib.util.find_spec("deepagents_code") is None:
        pytest.skip("dcode requires Python 3.12+ and the required dependency")
    from .test_dcode_harness import response

    monkeypatch.setenv(ENV, json.dumps(THINKING_OFF_LIMITS))
    repo = _scaffold(tmp_path)
    selected = build_player_config(
        cwd=repo,
        dcode_home=os.environ["DEEPAGENTS_HOME"],
        skills=["skills"],
        memory=["AGENTS.md"],
        repository_instructions=["AGENTS.md"],
    )
    clients, requests = [], []

    async def run():
        entered = asyncio.Event()
        settled = asyncio.Event()

        async def exchange(request):
            body = json.loads(request.content)
            requests.append(body)
            assert body["model"] == "workhorse" and body["max_completion_tokens"] == 8192
            assert body["chat_template_kwargs"] == {"enable_thinking": False}
            if outcome == "provider_error":
                return httpx.Response(
                    400,
                    json={
                        "error": {"message": "synthetic failure", "type": "invalid_request_error"}
                    },
                )
            if outcome == "empty_terminal":
                return response(body, text="")
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                settled.set()

        transport = httpx.MockTransport(exchange)

        def sync_builder(*args, **kwargs):
            client = httpx.Client(transport=transport)
            clients.append(client)
            return client

        def async_builder(*args, **kwargs):
            client = httpx.AsyncClient(transport=transport)
            clients.append(client)
            return client

        harness = LangGraphHarness(
            "openai:workhorse", backend=_backend(repo), player_config=selected
        )
        with (
            patch(
                "langchain_openai.chat_models._client_utils._build_sync_httpx_client",
                side_effect=sync_builder,
            ),
            patch(
                "langchain_openai.chat_models._client_utils._build_async_httpx_client",
                side_effect=async_builder,
            ),
        ):
            task = asyncio.create_task(_collect(harness, repo))
            if outcome == "cancel":
                await asyncio.wait_for(entered.wait(), 5)
                assert not any(client.is_closed for client in clients)
                await harness.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert settled.is_set()
            elif outcome == "empty_terminal":
                # 26 October 2026 (step 2, census GKF-123): an empty final
                # answer is logged and the turn ends as usual.
                events = await task
                assert any(isinstance(event, ResultMessageEvent) for event in events)
            else:
                with pytest.raises(LangGraphHarnessError):
                    await task
        assert harness._ainvoke_task is None
        assert len(requests) == 1
        assert len(clients) == 2 and all(client.is_closed for client in clients)

    asyncio.run(run())


def test_player_limits_path_builds_reasoning_replay_model(monkeypatch):
    """Coding speed fix A also reaches the Player through the limits carrier."""
    from guardkitfactory.harness.reasoning_replay import ReasoningReplayChatOpenAI

    monkeypatch.setenv(ENV, json.dumps(LIMITS))
    player = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("player")
    assert isinstance(player, ReasoningReplayChatOpenAI)
    assert player.max_tokens == 8192
    assert player.profile["max_input_tokens"] == 131072
    coach = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("coach")
    assert isinstance(coach, ReasoningReplayChatOpenAI)
    specialist = LangGraphHarness("openai:workhorse")._resolve_model_for_invoke("specialist")
    assert type(specialist) is ChatOpenAI
