"""Configuration loading and validation."""

import logging
import os
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator

logger = logging.getLogger("ic_digital_twin.config")


class SlackConfig(BaseModel):
    bot_token: SecretStr
    app_token: SecretStr

    @field_validator("bot_token", "app_token")
    @classmethod
    def check_not_empty(cls, v: SecretStr) -> SecretStr:
        if not v.get_secret_value().strip():
            raise ValueError("Token cannot be empty")
        return v


class ClaudeCodeConfig(BaseModel):
    """Config for Claude Code CLI subprocess invocations."""

    timeout_seconds: int = 840
    working_directory: str = str(Path.cwd())


class PersonalityConfig(BaseModel):
    """Bot personality loaded from personality.yaml."""

    name: str = "Bot"
    team: str = ""
    organization: str = ""
    role: str = "assistant"
    creator: str = ""
    delegate_map: dict[str, str] = Field(default_factory=dict)
    bot_roster: list[dict[str, str]] = Field(default_factory=list)
    guardrails: Optional[str] = None
    writing_rules: Optional[str] = None
    read_only: bool = False
    digital_twin_of: Optional[str] = None

    @classmethod
    def from_yaml(cls, path: Path) -> "PersonalityConfig":
        """Load personality config from a YAML file. Returns defaults if file not found."""
        if not path.exists():
            logger.warning(f"Personality file not found at {path}, using defaults")
            return cls()
        with open(path) as f:
            data = yaml.safe_load(f) or {}
        return cls.model_validate(data)


class Config(BaseModel):
    slack: SlackConfig
    claude_code: ClaudeCodeConfig = ClaudeCodeConfig()
    personality: PersonalityConfig = PersonalityConfig()
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Config":
        personality_path = Path(os.environ.get("PERSONALITY_FILE", "personality.yaml"))
        personality = PersonalityConfig.from_yaml(personality_path)

        # Allow BOT_NAME env var to override the YAML name
        bot_name_override = os.environ.get("BOT_NAME")
        if bot_name_override:
            personality.name = bot_name_override

        return cls(
            slack=SlackConfig(
                bot_token=SecretStr(os.environ["SLACK_BOT_TOKEN"]),
                app_token=SecretStr(os.environ["SLACK_APP_TOKEN"]),
            ),
            claude_code=ClaudeCodeConfig(
                working_directory=os.environ.get(
                    "BOT_WORKING_DIR", str(Path.cwd())
                ),
            ),
            personality=personality,
            log_level=os.environ.get("LOG_LEVEL", "INFO"),
        )
