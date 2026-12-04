"""Standalone screening defaults to the Anthropic API (environment.use_screening_provider)."""
from ber_core.environment import MANAGED_VARS, use_screening_provider


def _key_file(tmp_path, text="ANTHROPIC_API_KEY=sk-file\n"):
    path = tmp_path / "anthropic.env"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_defaults_to_anthropic_key_from_key_file(tmp_path):
    env = {"BER_ANTHROPIC_ENV_FILE": _key_file(tmp_path), "BER_LLM_PROVIDER": "codex_cli"}
    assert use_screening_provider(environ=env) == "anthropic_key"
    assert env["BER_LLM_PROVIDER"] == "anthropic_key"
    assert env["ANTHROPIC_API_KEY"] == "sk-file"


def test_key_file_accepts_export_and_quotes(tmp_path):
    env = {"BER_ANTHROPIC_ENV_FILE": _key_file(tmp_path, "# k\nexport ANTHROPIC_API_KEY='sk-q'\n")}
    use_screening_provider(environ=env)
    assert env["ANTHROPIC_API_KEY"] == "sk-q"


def test_exported_key_wins_over_file(tmp_path):
    env = {"BER_ANTHROPIC_ENV_FILE": _key_file(tmp_path), "ANTHROPIC_API_KEY": "sk-env"}
    use_screening_provider(environ=env)
    assert env["ANTHROPIC_API_KEY"] == "sk-env"


def test_injection_is_exclusive(tmp_path):
    """A higher-precedence credential must not outrank the screening key."""
    env = {var: "stale" for var in MANAGED_VARS}
    env.pop("ANTHROPIC_API_KEY")
    env["BER_ANTHROPIC_ENV_FILE"] = _key_file(tmp_path)
    use_screening_provider(environ=env)
    assert {v for v in MANAGED_VARS if v in env} == {"ANTHROPIC_API_KEY"}


def test_no_key_keeps_current_provider_and_warns(tmp_path):
    warnings = []
    env = {"BER_ANTHROPIC_ENV_FILE": str(tmp_path / "missing.env"), "BER_LLM_PROVIDER": "claude_cli"}
    assert use_screening_provider(environ=env, warn=warnings.append) is None
    assert env["BER_LLM_PROVIDER"] == "claude_cli"
    assert "ANTHROPIC_API_KEY" not in env
    assert warnings and "claude_cli" in warnings[0]


def test_explicit_and_env_override(tmp_path):
    env = {"BER_SCREEN_PROVIDER": "codex_cli", "BER_ANTHROPIC_ENV_FILE": _key_file(tmp_path)}
    assert use_screening_provider(environ=env) == "codex_cli"
    assert env["BER_LLM_PROVIDER"] == "codex_cli" and "ANTHROPIC_API_KEY" not in env
    env = {"BER_SCREEN_PROVIDER": "codex_cli"}
    assert use_screening_provider("claude_cli", environ=env) == "claude_cli"


def test_managed_runs_are_untouched(tmp_path):
    env = {"BER_MANAGED_RUN": "1", "BER_LLM_PROVIDER": "claude_token",
           "BER_ANTHROPIC_ENV_FILE": _key_file(tmp_path)}
    before = dict(env)
    assert use_screening_provider(environ=env) is None
    assert env == before
