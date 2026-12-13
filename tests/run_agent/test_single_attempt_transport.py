"""The existing single-attempt setting must not silently recover by replay."""

from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from openai import APIConnectionError, APITimeoutError


@pytest.mark.parametrize("error_type", [APIConnectionError, APITimeoutError])
def test_single_attempt_disables_primary_transport_recovery(error_type, monkeypatch):
    from agent import agent_runtime_helpers

    new_client = Mock(name="new_client")
    agent = SimpleNamespace(
        _fallback_activated=False,
        provider="custom",
        model="test/model",
        api_key="test-credential",
        api_mode="chat_completions",
        base_url="https://selected.example.test/v1",
        client=Mock(name="original_client"),
        _primary_runtime={
            "model": "test/model", "provider": "custom",
            "base_url": "https://selected.example.test/v1",
            "api_mode": "chat_completions", "api_key": "test-credential",
            "client_kwargs": {"base_url": "https://selected.example.test/v1"},
        },
        _is_openrouter_url=lambda: False,
        _create_openai_client=Mock(return_value=new_client),
        _close_openai_client=Mock(),
        _vprint=Mock(), log_prefix="",
    )
    sleep = Mock()
    monkeypatch.setattr(agent_runtime_helpers.time, "sleep", sleep)
    error = error_type(request=httpx.Request("POST", agent.base_url))

    assert not agent_runtime_helpers.try_recover_primary_transport(
        agent, error, retry_count=1, max_retries=1,
    )
    agent._create_openai_client.assert_not_called()
    agent._close_openai_client.assert_not_called()
    sleep.assert_not_called()

    # Multi-attempt configurations keep their established recovery behavior.
    assert agent_runtime_helpers.try_recover_primary_transport(
        agent, error, retry_count=3, max_retries=3,
    )
    agent._create_openai_client.assert_called_once()
    assert agent.client is new_client
