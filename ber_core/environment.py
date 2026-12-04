"""Standalone configuration without rehydrating a managed tenant's secrets."""
import os

MANAGED_VARS = (
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_PROFILE", "ANTHROPIC_FEDERATION_RULE_ID", "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_SERVICE_ACCOUNT_ID", "ANTHROPIC_IDENTITY_TOKEN",
    "ANTHROPIC_IDENTITY_TOKEN_FILE", "OPENROUTER_API_KEY",
    "OPENAI_API_KEY", "CODEX_API_KEY",
)
PROVIDER_KEY = {"claude_token": "CLAUDE_CODE_OAUTH_TOKEN",
                "anthropic_key": "ANTHROPIC_API_KEY", "openrouter": "OPENROUTER_API_KEY"}


def load_local_env(path, **kwargs):
    """Load standalone defaults; server children already have a complete env."""
    if os.environ.get("BER_MANAGED_RUN") == "1":
        return False
    try:
        from dotenv import load_dotenv
    except ImportError:
        return False
    return load_dotenv(path, **kwargs)


def enforce_credentials(env, provider):
    """Final spawn boundary, including libraries which load their own dotenv."""
    if env.get("BER_MANAGED_RUN") == "1":
        allowed = PROVIDER_KEY.get(provider)
        for key in MANAGED_VARS:
            if key != allowed:
                env.pop(key, None)
        if allowed and not env.get(allowed):
            raise ValueError(f"Missing credential for {provider}; refusing host fallback")
    return env


# --- Screening provider ----------------------------------------------------------
# Abstract screening is many small, cheap calls, so standalone runs default to the
# Anthropic API (a prepaid key) rather than the host's CLI login. The key comes
# from ANTHROPIC_API_KEY, else a KEY=VALUE file outside the repo
# (BER_ANTHROPIC_ENV_FILE, default ~/.config/ber/anthropic.env) so it never sits in
# .env.local, which dev.sh exports into the studio workers. Studio-managed runs
# are left alone: the studio decides the provider and credential per owner.
SCREEN_PROVIDER_DEFAULT = "anthropic_key"
ANTHROPIC_ENV_FILE = "~/.config/ber/anthropic.env"


def _read_key_file(path, name):
    """The value of ``name`` in a KEY=VALUE file, or '' (missing file or key)."""
    from pathlib import Path
    p = Path(path).expanduser()
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, sep, value = line.partition("=")
        if sep and key.strip() == name:
            return value.strip().strip("'\"")
    return ""


def use_screening_provider(explicit=None, environ=None, warn=None):
    """Point this (standalone) screening process at its LLM provider.

    Precedence: ``explicit`` (a ``--provider`` flag) > ``BER_SCREEN_PROVIDER`` >
    ``anthropic_key``. For ``anthropic_key`` the key is injected EXCLUSIVELY: every
    other managed credential is cleared, because a stray ANTHROPIC_AUTH_TOKEN or
    CLAUDE_CODE_USE_* would outrank it in the Claude CLI. With no key available the
    process keeps its normal provider (``BER_LLM_PROVIDER``) and a warning says so.

    Returns the provider now in force for screening, or None when nothing changed.
    """
    import sys
    env = os.environ if environ is None else environ
    warn = warn or (lambda msg: print(msg, file=sys.stderr, flush=True))
    if env.get("BER_MANAGED_RUN") == "1":
        return None
    provider = (explicit or env.get("BER_SCREEN_PROVIDER")
                or SCREEN_PROVIDER_DEFAULT).strip().lower()
    if provider != "anthropic_key":
        env["BER_LLM_PROVIDER"] = provider
        return provider
    key = env.get("ANTHROPIC_API_KEY") or _read_key_file(
        env.get("BER_ANTHROPIC_ENV_FILE") or ANTHROPIC_ENV_FILE, "ANTHROPIC_API_KEY")
    if not key:
        fallback = env.get("BER_LLM_PROVIDER") or "codex_cli"
        warn(f"Screening: no Anthropic API key (ANTHROPIC_API_KEY or "
             f"{env.get('BER_ANTHROPIC_ENV_FILE') or ANTHROPIC_ENV_FILE}); "
             f"using BER_LLM_PROVIDER={fallback} instead")
        return None
    for var in MANAGED_VARS:
        env.pop(var, None)
    env["ANTHROPIC_API_KEY"] = key
    env["BER_LLM_PROVIDER"] = "anthropic_key"
    return "anthropic_key"
