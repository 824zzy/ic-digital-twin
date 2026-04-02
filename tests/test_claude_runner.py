"""Tests for ClaudeCodeRunner command construction and error handling."""

import asyncio
from unittest.mock import AsyncMock, patch

from ic_digital_twin.claude_runner import DISALLOWED_TOOLS_READ_ONLY, ClaudeCodeRunner
from ic_digital_twin.config import ClaudeCodeConfig


class TestReadOnlyDisallowedTools:
    """Verify --disallowedTools flag is correctly applied based on read_only."""

    def test_disallowed_tools_present_when_read_only(self):
        runner = ClaudeCodeRunner(ClaudeCodeConfig(), read_only=True)
        cmd = runner._build_command("hello", "system", "sess-123", is_new_session=True)
        assert "--disallowedTools" in cmd
        # All blocked tools should appear in the command
        for tool in DISALLOWED_TOOLS_READ_ONLY:
            assert tool in cmd

    def test_disallowed_tools_absent_when_not_read_only(self):
        runner = ClaudeCodeRunner(ClaudeCodeConfig(), read_only=False)
        cmd = runner._build_command("hello", "system", "sess-123", is_new_session=True)
        assert "--disallowedTools" not in cmd


class TestStaleSessionFallback:
    """Verify that a stale session (--resume fails) retries as a new session."""

    def _make_mock_process(self, returncode, stdout=b"", stderr=b""):
        proc = AsyncMock()
        proc.returncode = returncode
        proc.communicate = AsyncMock(return_value=(stdout, stderr))
        return proc

    def test_stale_session_retries_as_new(self):
        """When --resume gets 'No conversation found', retry with --session-id."""
        runner = ClaudeCodeRunner(ClaudeCodeConfig(working_directory="/tmp"))

        call_count = 0
        stale_proc = self._make_mock_process(
            returncode=1,
            stderr=b"No conversation found with session ID: 3b79025c-bbd9-4596-b802-28192b936d3d",
        )
        success_stdout = b'[{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":"Hello!"}]}}]'
        success_proc = self._make_mock_process(returncode=0, stdout=success_stdout)

        original_create = asyncio.create_subprocess_exec

        async def mock_create(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return stale_proc
            return success_proc

        with patch("asyncio.create_subprocess_exec", side_effect=mock_create):
            result = asyncio.get_event_loop().run_until_complete(
                runner.run("hello", "system prompt", "sess-123", is_new_session=False)
            )

        assert call_count == 2, f"Expected 2 calls (resume + new), got {call_count}"
        assert result.text == "Hello!"
        assert not result.is_error

    def test_non_stale_error_does_not_retry(self):
        """Other errors should not trigger the fallback."""
        runner = ClaudeCodeRunner(ClaudeCodeConfig(working_directory="/tmp"))

        error_proc = self._make_mock_process(
            returncode=1,
            stderr=b"Some other error",
        )

        async def mock_create(*args, **kwargs):
            return error_proc

        with patch("asyncio.create_subprocess_exec", side_effect=mock_create):
            result = asyncio.get_event_loop().run_until_complete(
                runner.run("hello", "system prompt", "sess-123", is_new_session=False)
            )

        assert result.is_error
        assert "Hit a snag" in result.text
