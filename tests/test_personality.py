"""Tests for system prompt generation.

Verifies prompt structure, configurable personality, and guardrail presence.
"""

import re

import pytest

from ic_digital_twin.config import PersonalityConfig
from ic_digital_twin.personality import DEFAULT_GUARDRAILS, READ_ONLY_GUARDRAIL, PersonalityGenerator


@pytest.fixture
def config() -> PersonalityConfig:
    """A realistic config similar to what personality.yaml provides."""
    return PersonalityConfig(
        name="TestBot",
        team="Platform",
        organization="Acme",
        role="technical assistant",
        delegate_map={"Frontend": "Alice"},
    )


@pytest.fixture
def generator(config: PersonalityConfig) -> PersonalityGenerator:
    return PersonalityGenerator(config)


@pytest.fixture
def system_prompt(generator: PersonalityGenerator) -> str:
    return generator.generate_system_prompt()


# ---------------------------------------------------------------------------
# Guardrail presence
# ---------------------------------------------------------------------------


class TestGuardrailPresence:
    """Verify guardrails are included in the generated prompt."""

    def test_secret_protection_in_prompt(self, system_prompt: str):
        assert "secret" in system_prompt.lower()

    def test_secret_protection_in_defaults(self):
        assert "token" in DEFAULT_GUARDRAILS.lower()
        assert "password" in DEFAULT_GUARDRAILS.lower()
        assert "credential" in DEFAULT_GUARDRAILS.lower()


# ---------------------------------------------------------------------------
# System prompt structure
# ---------------------------------------------------------------------------


class TestSystemPromptStructure:
    """General system prompt correctness."""

    def test_includes_bot_identity(self, system_prompt: str):
        assert "You are TestBot" in system_prompt

    def test_includes_team_and_org(self, system_prompt: str):
        assert "Platform" in system_prompt
        assert "Acme" in system_prompt

    def test_includes_delegate_map(self, system_prompt: str):
        assert "Alice" in system_prompt

    def test_includes_timestamp(self, system_prompt: str):
        assert re.search(r"\d{4}-\d{2}-\d{2}", system_prompt)

    def test_thread_context_appended_when_provided(self, generator: PersonalityGenerator):
        prompt = generator.generate_system_prompt(thread_context="user: hello\nBot: hi")
        assert "Thread context so far:" in prompt
        assert "user: hello" in prompt

    def test_thread_context_absent_when_empty(self, system_prompt: str):
        assert "Thread context so far:" not in system_prompt


# ---------------------------------------------------------------------------
# Configurable personality
# ---------------------------------------------------------------------------


class TestConfigurablePersonality:
    """Verify the bot identity is driven by config, not hardcoded."""

    def test_custom_name(self):
        config = PersonalityConfig(name="Helper")
        gen = PersonalityGenerator(config)
        prompt = gen.generate_system_prompt()
        assert "You are Helper" in prompt

    def test_custom_team_and_org(self):
        config = PersonalityConfig(name="Botty", team="Platform", organization="Acme")
        gen = PersonalityGenerator(config)
        prompt = gen.generate_system_prompt()
        assert "Platform" in prompt
        assert "Acme" in prompt

    def test_no_team_or_org(self):
        config = PersonalityConfig(name="Solo")
        gen = PersonalityGenerator(config)
        prompt = gen.generate_system_prompt()
        assert "You are Solo, an assistant." in prompt
        assert "team" not in prompt.split("You are Solo")[1].split("\n")[0]

    def test_custom_guardrails_override(self):
        config = PersonalityConfig(guardrails="CUSTOM SAFETY RULES: be nice")
        gen = PersonalityGenerator(config)
        prompt = gen.generate_system_prompt()
        assert "CUSTOM SAFETY RULES" in prompt

    def test_defaults_when_no_yaml(self):
        config = PersonalityConfig()
        gen = PersonalityGenerator(config)
        prompt = gen.generate_system_prompt()
        assert "You are Bot, an assistant." in prompt

    def test_creator_in_prompt(self):
        config = PersonalityConfig(name="Jarvis", creator="Tony Stark")
        gen = PersonalityGenerator(config)
        prompt = gen.generate_system_prompt()
        assert "Tony Stark" in prompt


# ---------------------------------------------------------------------------
# Read-only mode
# ---------------------------------------------------------------------------


class TestReadOnlyMode:
    """Verify read-only mode changes the system prompt correctly."""

    def test_identity_includes_read_only_tag(self):
        config = PersonalityConfig(name="Bot", role="assistant", read_only=True)
        gen = PersonalityGenerator(config)
        prompt = gen.generate_system_prompt()
        assert "(read-only mode)" in prompt

    def test_read_only_guardrail_in_prompt(self):
        config = PersonalityConfig(name="Bot", read_only=True)
        gen = PersonalityGenerator(config)
        prompt = gen.generate_system_prompt()
        assert "READ-ONLY mode" in prompt
        assert READ_ONLY_GUARDRAIL in prompt

    def test_default_mode_no_read_only_content(self):
        config = PersonalityConfig(name="Bot")
        gen = PersonalityGenerator(config)
        prompt = gen.generate_system_prompt()
        assert "(read-only mode)" not in prompt
        assert READ_ONLY_GUARDRAIL not in prompt
