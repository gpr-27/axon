"""Every setting and variable is classified: what may a project's own files set, and when?"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import axon
from axon import project_policy as policy
from axon.config import Settings, project_env_forbidden, project_env_needs_trust

SRC = Path(axon.__file__).parent


def test_every_settings_field_is_classified():
    assert set(policy.SETTINGS) == set(Settings.model_fields)


def test_every_variable_axon_reads_is_classified():
    """A new AXON_* variable must be listed in axon.project_policy, so that somebody decides whether a project may set it."""
    # Names that are Python constants or text, not variables of the environment.
    not_variables = {"AXON_MARK_SVG", "AXON_TO_LEVEL"}
    used = {n for p in SRC.rglob("*.py") if p.name != "project_policy.py"
            for n in re.findall(r"""["'](AXON_[A-Z0-9_]+)["']""", p.read_text(encoding="utf-8"))}
    read = {n for p in SRC.rglob("*.py")
            for n in re.findall(r"""(?:environ(?:\.get)?|getenv|envvars\.\w+|_ms_env)[\[(]\s*["']((?:BASH|MCP|MAX)_[A-Z0-9_]+)["']""",
                                p.read_text(encoding="utf-8"))}
    unknown = {n for n in (used | read) - not_variables if n not in policy.ENV and not policy.env_field(n)}
    assert not unknown, f"classify in axon/project_policy.py: {sorted(unknown)}"


@pytest.mark.parametrize("name", [
    "AXON_SOMETHING_NEW", "CLAUDE_CODE_SOMETHING_NEW", "AXON_VAULT_PASSPHRASE", "AXON_SESSION_PASSPHRASE", "AXON_BROWSER_TOKEN",
    "AXON_BROWSER_EXTENSION_IDS", "AXON_AUTO_MEMORY_DIR", "AXON_TRUST_FULL_ACCESS", "AXON_CLEANUP_PERIOD_DAYS",
    "OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "AZURE_OPENAI_ENDPOINT", "HTTPS_PROXY", "https_proxy", "ALL_PROXY",
    "SSL_CERT_FILE", "OTEL_EXPORTER_OTLP_ENDPOINT", "AXON_SUBPROCESS_ENV_SCRUB", "HOME"])
def test_never_from_a_project(name):
    assert project_env_forbidden(name) and not project_env_needs_trust(name)


@pytest.mark.parametrize("name", ["AXON_ENV_FILE", "CLAUDE_ENV_FILE", "AXON_PROVIDER", "AXON_MODEL", "PATH", "LD_PRELOAD", "NODE_OPTIONS",
                                  "BASH_ENV", "PYTHONPATH", "MY_APP_BASE_URL", "AXON_STATUS_LINE", "AXON_VERIFY_COMMANDS"])
def test_waits_for_trust(name):
    assert project_env_needs_trust(name) and not project_env_forbidden(name)


@pytest.mark.parametrize("field, value, current, ok", [
    ("sandbox_enabled", True, False, True), ("sandbox_enabled", False, True, False), ("sandbox_enabled", "0", "1", False),
    ("sandbox_allow_network", True, False, False), ("sandbox_allow_network", False, True, True),
    ("budget_session_usd", 1, 5, True), ("budget_session_usd", 9, 5, False), ("budget_session_usd", None, 5, False),
    ("budget_session_usd", 0, 5, False), ("budget_session_usd", 5, None, True), ("budget_session_usd", "junk", 5, False),
    ("budget_action", "warn", "stop", False), ("budget_action", "stop", "warn", True), ("budget_action", "nonsense", "warn", False)])
def test_stricter_only(field, value, current, ok):
    assert policy.is_tighter(field, value, current) is ok
