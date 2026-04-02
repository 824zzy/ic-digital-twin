"""Tests for streaming progress parsing and stream output extraction."""

import json

import pytest

from ic_digital_twin.claude_runner import ClaudeCodeRunner, ClaudeCodeConfig


@pytest.fixture
def runner():
    return ClaudeCodeRunner(ClaudeCodeConfig(working_directory="/tmp"))


# -- _parse_progress_event --------------------------------------------------

class TestParseProgressEvent:
    def test_tool_use_bash(self, runner):
        line = json.dumps({
            "type": "assistant",
            "message": {"content": [
                {"type": "tool_use", "name": "Bash",
                 "input": {"command": "git log --oneline -10"}},
            ]},
        })
        assert runner._parse_progress_event(line) == "Running `git log --oneline -10`"

    def test_tool_use_read(self, runner):
        line = json.dumps({
            "type": "assistant",
            "message": {"content": [
                {"type": "tool_use", "name": "Read",
                 "input": {"file_path": "/home/user/src/bot.py"}},
            ]},
        })
        assert runner._parse_progress_event(line) == "Reading bot.py..."

    def test_tool_use_grep(self, runner):
        line = json.dumps({
            "type": "assistant",
            "message": {"content": [
                {"type": "tool_use", "name": "Grep",
                 "input": {"pattern": "authentication"}},
            ]},
        })
        assert runner._parse_progress_event(line) == "Searching for 'authentication'..."

    def test_tool_use_mcp_jira(self, runner):
        line = json.dumps({
            "type": "assistant",
            "message": {"content": [
                {"type": "tool_use",
                 "name": "mcp__atlassian-jira__jira_search",
                 "input": {}},
            ]},
        })
        assert runner._parse_progress_event(line) == "Jira: search..."

    def test_tool_use_mcp_github_dotcom(self, runner):
        line = json.dumps({
            "type": "assistant",
            "message": {"content": [
                {"type": "tool_use",
                 "name": "mcp__github-dotcom__list_pull_requests",
                 "input": {}},
            ]},
        })
        assert runner._parse_progress_event(line) == "GitHub: list pull requests..."

    def test_tool_use_mcp_github_ghe(self, runner):
        line = json.dumps({
            "type": "assistant",
            "message": {"content": [
                {"type": "tool_use",
                 "name": "mcp__github__search_code",
                 "input": {}},
            ]},
        })
        assert runner._parse_progress_event(line) == "GitHub (GHE): search code..."

    def test_skip_tool_search(self, runner):
        line = json.dumps({
            "type": "assistant",
            "message": {"content": [
                {"type": "tool_use", "name": "ToolSearch", "input": {}},
            ]},
        })
        assert runner._parse_progress_event(line) is None

    def test_skip_agent(self, runner):
        line = json.dumps({
            "type": "assistant",
            "message": {"content": [
                {"type": "tool_use", "name": "Agent", "input": {}},
            ]},
        })
        assert runner._parse_progress_event(line) is None

    def test_thinking_ignored(self, runner):
        """Thinking events should not produce progress messages."""
        line = json.dumps({
            "type": "assistant",
            "message": {"content": [
                {"type": "thinking", "text": "Let me think about this..."},
            ]},
        })
        assert runner._parse_progress_event(line) is None

    def test_non_assistant_event(self, runner):
        line = json.dumps({"type": "system", "subtype": "init"})
        assert runner._parse_progress_event(line) is None

    def test_result_event(self, runner):
        line = json.dumps({
            "type": "result", "subtype": "success",
            "cost_usd": 0.01, "duration_ms": 5000,
        })
        assert runner._parse_progress_event(line) is None

    def test_invalid_json(self, runner):
        assert runner._parse_progress_event("not json") is None

    def test_empty_line(self, runner):
        assert runner._parse_progress_event("") is None
        assert runner._parse_progress_event("  \n") is None


# -- _format_tool_label ------------------------------------------------------

class TestFormatToolLabel:
    def test_bash_with_command(self, runner):
        label = runner._format_tool_label("Bash", {"command": "ls -la"})
        assert label == "Running `ls -la`"

    def test_bash_long_command_truncated(self, runner):
        cmd = "find / -name '*.py' -exec grep -l 'import asyncio' {} \\; | sort | head -20"
        label = runner._format_tool_label("Bash", {"command": cmd})
        assert len(label) < 80
        assert label.endswith("`")

    def test_bash_no_command(self, runner):
        assert runner._format_tool_label("Bash", {}) == "Running command..."

    def test_read_extracts_filename(self, runner):
        label = runner._format_tool_label(
            "Read", {"file_path": "/Users/me/Codes/ic-digital-twin/src/bot.py"},
        )
        assert label == "Reading bot.py..."

    def test_grep_shows_pattern(self, runner):
        label = runner._format_tool_label("Grep", {"pattern": "def run"})
        assert label == "Searching for 'def run'..."

    def test_glob_shows_pattern(self, runner):
        label = runner._format_tool_label("Glob", {"pattern": "**/*.py"})
        assert label == "Finding files matching '**/*.py'..."

    def test_web_search(self, runner):
        label = runner._format_tool_label(
            "WebSearch", {"query": "asyncio subprocess streaming"},
        )
        assert label == "Searching web for 'asyncio subprocess streaming'..."

    def test_generic_mcp_fallback(self, runner):
        label = runner._format_tool_label(
            "mcp__custom-server__do_something", {},
        )
        assert label == "custom-server: do something..."

    def test_unknown_tool(self, runner):
        assert runner._format_tool_label("SomeNewTool", {}) == "SomeNewTool..."


# -- _parse_stream_output ----------------------------------------------------

class TestParseStreamOutput:
    def _make_event(self, data: dict) -> bytes:
        return (json.dumps(data) + "\n").encode()

    def test_simple_response(self, runner):
        lines = [
            self._make_event({"type": "system", "subtype": "init",
                              "session_id": "sess-abc"}),
            self._make_event({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Hello world"},
            ]}}),
            self._make_event({"type": "result", "subtype": "success",
                              "cost_usd": 0.005, "duration_ms": 1200,
                              "session_id": "sess-abc"}),
        ]
        resp = runner._parse_stream_output(lines, "fallback-id")
        assert resp.text == "Hello world"
        assert resp.cost_usd == 0.005
        assert resp.duration_ms == 1200
        assert resp.session_id == "sess-abc"
        assert resp.is_error is False

    def test_keeps_last_assistant_text(self, runner):
        """When multiple assistant text messages exist, keep only the last."""
        lines = [
            self._make_event({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Intermediate thought"},
            ]}}),
            self._make_event({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {}},
            ]}}),
            self._make_event({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Final answer"},
            ]}}),
            self._make_event({"type": "result", "subtype": "success",
                              "cost_usd": 0.01, "duration_ms": 3000}),
        ]
        resp = runner._parse_stream_output(lines, "fallback-id")
        assert resp.text == "Final answer"

    def test_empty_output(self, runner):
        resp = runner._parse_stream_output([], "fallback-id")
        assert "no text back" in resp.text.lower() or "Try rephrasing" in resp.text

    def test_invalid_json_lines_skipped(self, runner):
        lines = [
            b"not json\n",
            self._make_event({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Valid response"},
            ]}}),
        ]
        resp = runner._parse_stream_output(lines, "fallback-id")
        assert resp.text == "Valid response"

    def test_uses_fallback_session_id(self, runner):
        lines = [
            self._make_event({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Hi"},
            ]}}),
        ]
        resp = runner._parse_stream_output(lines, "my-fallback")
        assert resp.session_id == "my-fallback"
