"""Prepaid API key running out of credit: fall back to the host login, or stop.

Drives the real ``_cli_call_claude`` with a fake subprocess and asserts on the
CHILD environment, because that is what decides which credential is billed.
"""
from __future__ import annotations

import json
import subprocess

import pytest

from ber_core import claude_cli
from ber_core import usage_guard

CREDIT_ERROR = "Credit balance is too low"


def _envelope(result="ok", *, is_error=False):
    return json.dumps({"type": "result", "is_error": is_error, "result": result,
                       "session_id": "s", "total_cost_usd": 0.01,
                       "usage": {"input_tokens": 1, "output_tokens": 1}})


@pytest.fixture
def fake_run(monkeypatch):
    calls: list[dict] = []
    outputs: list[tuple[int, str, str]] = []

    def run(cmd, **kwargs):
        calls.append({"cmd": list(cmd), **kwargs})
        code, out, err = outputs.pop(0) if outputs else (0, _envelope(), "")
        return subprocess.CompletedProcess(cmd, code, out, err)

    guard_calls: list = []
    monkeypatch.setattr(claude_cli.subprocess, "run", run)
    monkeypatch.setattr(claude_cli, "_cli_help_text", lambda: "")
    monkeypatch.setattr(claude_cli, "_usage_guard",
                        lambda model=None: guard_calls.append(model))
    monkeypatch.setattr(claude_cli, "_log_dest_dir", None)
    monkeypatch.setenv("BER_LLM_PROVIDER", "anthropic_key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
    monkeypatch.delenv("BER_LLM_FALLBACK_PROVIDER", raising=False)
    monkeypatch.delenv("BER_MANAGED_RUN", raising=False)
    claude_cli._AUTH_LATCH.clear()
    claude_cli._FALLBACK.clear()
    usage_guard.reset_stop()
    yield calls, outputs, guard_calls
    claude_cli._AUTH_LATCH.clear()
    claude_cli._FALLBACK.clear()
    usage_guard.reset_stop()


def test_credit_exhaustion_switches_to_host_login_and_retries(fake_run, monkeypatch):
    calls, outputs, guard_calls = fake_run
    monkeypatch.setenv("BER_LLM_FALLBACK_PROVIDER", "claude_cli")
    outputs.append((1, _envelope(CREDIT_ERROR, is_error=True), ""))
    outputs.append((0, _envelope("the answer"), ""))

    resp = claude_cli.call_claude("prompt", "haiku", "doi")

    assert resp.text == "the answer"
    assert len(calls) == 2
    assert calls[0]["env"]["ANTHROPIC_API_KEY"] == "sk-test-key"
    # The exhausted key outranks the host login, so it must be gone on retry.
    assert "ANTHROPIC_API_KEY" not in calls[1]["env"]
    assert claude_cli.fallback_active()
    assert claude_cli.effective_provider() == "claude_cli"
    assert not claude_cli.run_halted()
    assert guard_calls == ["haiku"]  # the usage guard engages on the host login


def test_later_calls_stay_on_the_fallback(fake_run, monkeypatch):
    calls, outputs, _ = fake_run
    monkeypatch.setenv("BER_LLM_FALLBACK_PROVIDER", "claude_cli")
    outputs.append((1, "", CREDIT_ERROR))
    claude_cli.call_claude("p", "haiku", "a")
    claude_cli.call_claude("p", "haiku", "b")
    assert len(calls) == 3
    assert "ANTHROPIC_API_KEY" not in calls[2]["env"]


def test_in_flight_call_on_the_key_also_retries_on_the_fallback(fake_run, monkeypatch):
    """A second worker's call that started before the switch must not be lost."""
    calls, outputs, _ = fake_run
    monkeypatch.setenv("BER_LLM_FALLBACK_PROVIDER", "claude_cli")
    env_on_key = claude_cli._child_env()
    assert env_on_key["ANTHROPIC_API_KEY"] == "sk-test-key"
    assert claude_cli._activate_fallback("first", CREDIT_ERROR)   # worker A switched
    assert claude_cli._activate_fallback("second", CREDIT_ERROR)  # worker B joins it
    assert "ANTHROPIC_API_KEY" not in claude_cli._child_env()


def test_without_a_fallback_credit_exhaustion_stops_the_run(fake_run):
    calls, outputs, _ = fake_run
    outputs.append((1, _envelope(CREDIT_ERROR, is_error=True), ""))
    resp = claude_cli.call_claude("prompt", "haiku", "doi")
    assert resp.text == ""
    assert len(calls) == 1
    assert claude_cli.run_halted()
    with pytest.raises(SystemExit) as exc:
        claude_cli.raise_if_auth_failed()
    assert exc.value.code == 2


def test_credit_error_on_the_fallback_itself_stops_instead_of_looping(fake_run, monkeypatch):
    calls, outputs, _ = fake_run
    monkeypatch.setenv("BER_LLM_FALLBACK_PROVIDER", "claude_cli")
    outputs.append((1, "", CREDIT_ERROR))
    outputs.append((1, "", CREDIT_ERROR))
    resp = claude_cli.call_claude("prompt", "haiku", "doi")
    assert resp.text == ""
    assert len(calls) == 2
    assert claude_cli.run_halted()


def test_unsupported_fallback_name_is_ignored(fake_run, monkeypatch):
    calls, outputs, _ = fake_run
    monkeypatch.setenv("BER_LLM_FALLBACK_PROVIDER", "codex_cli")
    outputs.append((1, "", CREDIT_ERROR))
    claude_cli.call_claude("prompt", "haiku", "doi")
    assert len(calls) == 1
    assert not claude_cli.fallback_active()
    assert claude_cli.run_halted()


def test_scoped_caller_never_falls_back_to_the_host_login(fake_run, monkeypatch):
    """A hosted user's exhausted key must not start billing the operator."""
    calls, outputs, _ = fake_run
    monkeypatch.setenv("BER_LLM_FALLBACK_PROVIDER", "claude_cli")
    outputs.append((1, "", CREDIT_ERROR))
    with claude_cli.llm_context("anthropic_key", {"ANTHROPIC_API_KEY": "sk-user"}):
        resp = claude_cli.call_claude("prompt", "haiku", "doi")
        assert resp.text == ""
        assert claude_cli.run_halted()
    assert len(calls) == 1
    assert not claude_cli.fallback_active()


def test_answer_quoting_the_credit_phrase_is_not_an_error(fake_run, monkeypatch):
    calls, outputs, _ = fake_run
    monkeypatch.setenv("BER_LLM_FALLBACK_PROVIDER", "claude_cli")
    outputs.append((0, _envelope("The paper says: credit balance is too low."), ""))
    resp = claude_cli.call_claude("prompt", "haiku", "doi")
    assert "credit balance" in resp.text
    assert len(calls) == 1
    assert not claude_cli.fallback_active()
