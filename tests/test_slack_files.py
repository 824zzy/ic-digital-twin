"""Tests for Slack file download, text extraction, and cleanup."""

import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ic_digital_twin.bot import Bot
from ic_digital_twin.config import ClaudeCodeConfig, Config, PersonalityConfig, SlackConfig


@pytest.fixture
def bot():
    """Create a Bot instance with mocked Slack app."""
    config = Config(
        slack=SlackConfig(bot_token="xoxb-fake-token", app_token="xapp-fake-token"),
        claude_code=ClaudeCodeConfig(),
        personality=PersonalityConfig(name="TestBot"),
    )
    with patch("ic_digital_twin.bot.AsyncApp"):
        b = Bot(config)
        b.bot_user_id = "U_BOT"
    return b


# ---------------------------------------------------------------------------
# _download_slack_file
# ---------------------------------------------------------------------------


class TestDownloadSlackFile:
    """Tests for _download_slack_file."""

    @pytest.mark.asyncio
    async def test_skips_video(self, bot):
        result = await bot._download_slack_file(
            {"name": "clip.mp4", "mimetype": "video/mp4", "url_private_download": "https://x"}
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_skips_audio(self, bot):
        result = await bot._download_slack_file(
            {"name": "voice.ogg", "mimetype": "audio/ogg", "url_private_download": "https://x"}
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_skips_no_url(self, bot):
        result = await bot._download_slack_file({"name": "file.txt", "mimetype": "text/plain"})
        assert result is None

    @pytest.mark.asyncio
    async def test_skips_file_exceeding_max_size(self, bot):
        result = await bot._download_slack_file({
            "name": "huge.zip",
            "id": "F999",
            "mimetype": "application/zip",
            "url_private_download": "https://x",
            "size": bot._MAX_DOWNLOAD_BYTES + 1,
        })
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_cached_path(self, bot, tmp_path):
        cached = tmp_path / "F123_cached.txt"
        cached.write_text("cached")
        with patch.object(type(bot), "_SLACK_FILES_DIR", str(tmp_path)):
            result = await bot._download_slack_file({
                "name": "cached.txt",
                "id": "F123",
                "mimetype": "text/plain",
                "url_private_download": "https://x",
            })
        assert result == str(cached)

    @pytest.mark.asyncio
    async def test_sanitizes_path_traversal(self, bot, tmp_path):
        """Filenames with ../ should be sanitized to just the basename."""
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.headers = {}
        mock_resp.read = AsyncMock(return_value=b"data")

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=AsyncContextManager(mock_resp))

        with patch.object(type(bot), "_SLACK_FILES_DIR", str(tmp_path)):
            with patch.object(bot, "_get_http_session", return_value=mock_session):
                result = await bot._download_slack_file({
                    "name": "../../etc/passwd",
                    "id": "F666",
                    "mimetype": "text/plain",
                    "url_private_download": "https://x",
                })
        # Should write to the safe path, not escape the directory
        assert result is not None
        assert ".." not in result
        assert result.startswith(str(tmp_path))

    @pytest.mark.asyncio
    async def test_happy_path_download(self, bot, tmp_path):
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.headers = {}
        mock_resp.read = AsyncMock(return_value=b"image-bytes")

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=AsyncContextManager(mock_resp))

        with patch.object(type(bot), "_SLACK_FILES_DIR", str(tmp_path)):
            with patch.object(bot, "_get_http_session", return_value=mock_session):
                result = await bot._download_slack_file({
                    "name": "photo.jpg",
                    "id": "F001",
                    "mimetype": "image/jpeg",
                    "url_private_download": "https://files.slack.com/photo.jpg",
                })
        assert result is not None
        assert os.path.exists(result)
        with open(result, "rb") as f:
            assert f.read() == b"image-bytes"

    @pytest.mark.asyncio
    async def test_403_returns_none(self, bot, tmp_path):
        mock_resp = AsyncMock()
        mock_resp.status = 403
        mock_resp.headers = {}

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=AsyncContextManager(mock_resp))

        with patch.object(type(bot), "_SLACK_FILES_DIR", str(tmp_path)):
            with patch.object(bot, "_get_http_session", return_value=mock_session):
                result = await bot._download_slack_file({
                    "name": "secret.pdf",
                    "id": "F002",
                    "mimetype": "application/pdf",
                    "url_private_download": "https://files.slack.com/secret.pdf",
                })
        assert result is None

    @pytest.mark.asyncio
    async def test_content_length_guard(self, bot, tmp_path):
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.headers = {"Content-Length": str(bot._MAX_DOWNLOAD_BYTES + 1)}

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=AsyncContextManager(mock_resp))

        with patch.object(type(bot), "_SLACK_FILES_DIR", str(tmp_path)):
            with patch.object(bot, "_get_http_session", return_value=mock_session):
                result = await bot._download_slack_file({
                    "name": "big.tar.gz",
                    "id": "F003",
                    "mimetype": "application/gzip",
                    "url_private_download": "https://files.slack.com/big.tar.gz",
                })
        assert result is None


# ---------------------------------------------------------------------------
# _extract_message_text (file handling portion)
# ---------------------------------------------------------------------------


class TestExtractMessageTextFiles:
    """Tests for file handling in _extract_message_text."""

    @pytest.mark.asyncio
    async def test_image_gets_path_tag(self, bot, tmp_path):
        img_path = tmp_path / "F100_pic.png"
        img_path.write_bytes(b"\x89PNG")

        with patch.object(bot, "_download_slack_file", return_value=str(img_path)):
            result = await bot._extract_message_text({
                "text": "check this",
                "files": [{"name": "pic.png", "mimetype": "image/png"}],
            })
        assert "[Image: pic.png, path:" in result

    @pytest.mark.asyncio
    async def test_pdf_gets_path_tag(self, bot, tmp_path):
        pdf_path = tmp_path / "F101_doc.pdf"
        pdf_path.write_bytes(b"%PDF-1.4")

        with patch.object(bot, "_download_slack_file", return_value=str(pdf_path)):
            result = await bot._extract_message_text({
                "text": "",
                "files": [{"name": "doc.pdf", "mimetype": "application/pdf"}],
            })
        assert "[PDF: doc.pdf, path:" in result

    @pytest.mark.asyncio
    async def test_small_text_file_inlined(self, bot, tmp_path):
        txt_path = tmp_path / "F102_data.csv"
        txt_path.write_text("col1,col2\na,b\n")

        with patch.object(bot, "_download_slack_file", return_value=str(txt_path)):
            result = await bot._extract_message_text({
                "text": "",
                "files": [{"name": "data.csv", "mimetype": "text/csv"}],
            })
        assert "col1,col2" in result
        assert "```" in result

    @pytest.mark.asyncio
    async def test_large_text_file_gets_path(self, bot, tmp_path):
        big_path = tmp_path / "F103_big.json"
        big_path.write_text("x" * (bot._INLINE_TEXT_MAX_BYTES + 1))

        with patch.object(bot, "_download_slack_file", return_value=str(big_path)):
            result = await bot._extract_message_text({
                "text": "",
                "files": [{"name": "big.json", "mimetype": "application/json"}],
            })
        assert "path:" in result
        assert "```" not in result

    @pytest.mark.asyncio
    async def test_failed_download_shows_name_only(self, bot):
        with patch.object(bot, "_download_slack_file", return_value=None):
            result = await bot._extract_message_text({
                "text": "",
                "files": [{"name": "fail.zip", "mimetype": "application/zip"}],
            })
        assert result == "[File: fail.zip]"


# ---------------------------------------------------------------------------
# _cleanup_slack_files
# ---------------------------------------------------------------------------


class TestCleanupSlackFiles:
    """Tests for _cleanup_slack_files TTL logic."""

    def test_removes_old_files(self, bot, tmp_path):
        old_file = tmp_path / "old.txt"
        old_file.write_text("old")
        # Set mtime to 25 hours ago
        old_mtime = time.time() - (25 * 3600)
        os.utime(old_file, (old_mtime, old_mtime))

        with patch.object(type(bot), "_SLACK_FILES_DIR", str(tmp_path)):
            bot._cleanup_slack_files()

        assert not old_file.exists()

    def test_keeps_recent_files(self, bot, tmp_path):
        new_file = tmp_path / "new.txt"
        new_file.write_text("new")

        with patch.object(type(bot), "_SLACK_FILES_DIR", str(tmp_path)):
            bot._cleanup_slack_files()

        assert new_file.exists()

    def test_noop_when_dir_missing(self, bot):
        with patch.object(type(bot), "_SLACK_FILES_DIR", "/tmp/nonexistent_dir_xyz"):
            bot._cleanup_slack_files()  # Should not raise


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class AsyncContextManager:
    """Helper to make a mock work as an async context manager."""

    def __init__(self, return_value):
        self._value = return_value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, *args):
        pass
