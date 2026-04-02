"""Entry point for the bot."""

import asyncio
import logging
import shutil
import sys

from dotenv import load_dotenv

from ic_digital_twin.bot import Bot
from ic_digital_twin.config import Config


def setup_logging(level: str = "INFO") -> None:
    log_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def check_prerequisites() -> None:
    """Verify Claude Code CLI is installed and available."""
    if shutil.which("claude") is None:
        print(
            "Error: 'claude' CLI not found in PATH. "
            "Install Claude Code first: https://docs.anthropic.com/en/docs/claude-code",
            file=sys.stderr,
        )
        sys.exit(1)


def main() -> None:
    load_dotenv()
    check_prerequisites()

    try:
        config = Config.from_env()
    except Exception as e:
        print(f"Config error: {e}", file=sys.stderr)
        sys.exit(1)

    setup_logging(config.log_level)
    logger = logging.getLogger("ic_digital_twin.main")

    logger.info(f"Starting {config.personality.name} (engine=claude-code)")
    logger.info(f"Working directory: {config.claude_code.working_directory}")
    logger.info("Permission mode: bypassPermissions (all tools available)")

    try:
        bot = Bot(config)
        asyncio.run(bot.start())
    except KeyboardInterrupt:
        logger.info("Stopped.")
    except Exception as e:
        logger.error(f"Fatal: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
