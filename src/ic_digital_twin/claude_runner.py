"""Spawns Claude Code CLI as a subprocess for each message."""

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

from ic_digital_twin.config import ClaudeCodeConfig

logger = logging.getLogger("ic_digital_twin.claude_runner")


@dataclass(frozen=True)
class ClaudeResponse:
    """Parsed response from a `claude -p` invocation."""

    text: str
    session_id: Optional[str]
    cost_usd: Optional[float]
    duration_ms: Optional[int]
    is_error: bool


DISALLOWED_TOOLS_READ_ONLY = [
    "Write",
    "Edit",
    "NotebookEdit",
    "Bash(rm *)",
    "Bash(git commit *)",
    "Bash(git push *)",
    "mcp__github__create_*",
    "mcp__github__push_*",
    "mcp__github__merge_*",
    "mcp__github__delete_*",
    "mcp__github__update_*",
    "mcp__github__issue_write",
    "mcp__github__pull_request_review_write",
    "mcp__github__sub_issue_write",
    "mcp__atlassian-jira__jira_create_*",
    "mcp__atlassian-jira__jira_update_*",
    "mcp__atlassian-jira__jira_delete_*",
    "mcp__atlassian-jira__jira_transition_*",
    "mcp__atlassian-jira__jira_add_*",
    "mcp__atlassian-jira__jira_edit_*",
    "mcp__atlassian-jira__jira_remove_*",
    "mcp__atlassian-jira__jira_link_*",
    "mcp__confluence__confluence_createContent",
    "mcp__confluence__confluence_updateContent",
    "mcp__gmail__message-send",
    "mcp__gmail__message-respond",
    "mcp__office-powerpoint__*",
]


class ClaudeCodeRunner:
    """Runs Claude Code CLI in non-interactive mode (-p) as a subprocess.

    For new threads: uses --session-id to assign a UUID.
    For follow-ups: uses --resume to continue the session.
    """

    def __init__(self, config: ClaudeCodeConfig, read_only: bool = False):
        self.config = config
        self.read_only = read_only

    async def run(
        self,
        prompt: str,
        system_prompt: str,
        session_id: str,
        is_new_session: bool,
    ) -> ClaudeResponse:
        """Execute a Claude Code invocation and return the response.

        Args:
            prompt: The user's message text.
            system_prompt: System prompt with personality rules.
            session_id: UUID for the Claude Code session.
            is_new_session: If True, creates new session. If False, resumes.
        """
        cmd = self._build_command(prompt, system_prompt, session_id, is_new_session)

        logger.info(
            f"Running claude -p (session={session_id[:8]}..., "
            f"{'new' if is_new_session else 'resume'})"
        )

        try:
            env = self._build_env()
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.config.working_directory,
                env=env,
            )

            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=self.config.timeout_seconds,
            )

            stdout_str = stdout.decode("utf-8", errors="replace").strip()
            stderr_str = stderr.decode("utf-8", errors="replace").strip()

            if process.returncode != 0:
                # Detect stale session and retry with a fresh one
                if (
                    not is_new_session
                    and "No conversation found" in stderr_str
                ):
                    logger.warning(
                        f"Session {session_id[:8]}... is stale. "
                        f"Retrying as new session."
                    )
                    return await self.run(
                        prompt, system_prompt, session_id,
                        is_new_session=True,
                    )

                logger.error(
                    f"claude exited with code {process.returncode}: {stderr_str[:500]}"
                )
                return ClaudeResponse(
                    text="Hit a snag running that query. Mind trying again?",
                    session_id=session_id,
                    cost_usd=None,
                    duration_ms=None,
                    is_error=True,
                )

            response = self._parse_output(stdout_str, session_id)
            return response

        except asyncio.TimeoutError:
            logger.error(f"Claude Code timed out after {self.config.timeout_seconds}s")
            return ClaudeResponse(
                text="That took too long. Try a simpler question or ping me again.",
                session_id=session_id,
                cost_usd=None,
                duration_ms=None,
                is_error=True,
            )
        except Exception as e:
            logger.error(f"Failed to run Claude Code: {e}", exc_info=True)
            return ClaudeResponse(
                text="Something went wrong on my end. Try again in a sec.",
                session_id=session_id,
                cost_usd=None,
                duration_ms=None,
                is_error=True,
            )


    # Tools that are internal infrastructure, not user-visible work.
    _SKIP_TOOLS = {
        "ToolSearch", "Agent", "EnterPlanMode", "ExitPlanMode",
        "TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "TaskStop",
        "TaskOutput", "Skill", "AskUserQuestion",
    }

    async def run_streaming(
        self,
        prompt: str,
        system_prompt: str,
        session_id: str,
        is_new_session: bool,
        progress_callback: Optional[Callable[[str], Awaitable[None]]] = None,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> ClaudeResponse:
        """Execute Claude Code with streaming progress updates.

        Like run(), but reads stdout line-by-line so progress_callback can
        report tool usage to the caller in real time. If cancel_event is
        set, the subprocess is killed and a cancelled response is returned.
        """
        cmd = self._build_streaming_command(
            prompt, system_prompt, session_id, is_new_session,
        )

        logger.info(
            f"Running claude -p streaming (session={session_id[:8]}..., "
            f"{'new' if is_new_session else 'resume'})"
        )

        try:
            env = self._build_env()
            # Stream-json events can be very large (tool results with file
            # contents). Use a 10MB buffer to avoid LimitOverrunError.
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.config.working_directory,
                env=env,
                limit=10 * 1024 * 1024,  # 10 MB
            )

            # Accumulate raw lines so we can parse the full output later.
            raw_lines: list[bytes] = []

            async def _read_stdout():
                while True:
                    try:
                        line = await process.stdout.readline()
                    except Exception:
                        break
                    if not line:
                        break
                    raw_lines.append(line)
                    if progress_callback:
                        try:
                            msg = self._parse_progress_event(
                                line.decode("utf-8", errors="replace"),
                            )
                            if msg:
                                await progress_callback(msg)
                        except Exception as exc:
                            logger.debug(f"Progress callback error: {exc}")

            reader_task = asyncio.create_task(_read_stdout())

            # Kill the subprocess if the caller signals cancellation.
            async def _cancel_monitor():
                if cancel_event:
                    await cancel_event.wait()
                    logger.info("Cancel event set, killing subprocess")
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass

            cancel_task = asyncio.create_task(_cancel_monitor())

            try:
                await asyncio.wait_for(
                    process.wait(), timeout=self.config.timeout_seconds,
                )
            except asyncio.TimeoutError:
                process.kill()
                await reader_task
                cancel_task.cancel()
                logger.error(
                    f"Claude Code timed out after {self.config.timeout_seconds}s"
                )
                return ClaudeResponse(
                    text="That took too long. Try a simpler question or ping me again.",
                    session_id=session_id,
                    cost_usd=None,
                    duration_ms=None,
                    is_error=True,
                )

            await reader_task
            cancel_task.cancel()

            # Cancelled by caller.
            if cancel_event and cancel_event.is_set():
                return ClaudeResponse(
                    text="",
                    session_id=session_id,
                    cost_usd=None,
                    duration_ms=None,
                    is_error=True,
                )

            stderr_str = (await process.stderr.read()).decode(
                "utf-8", errors="replace"
            ).strip()

            if process.returncode != 0:
                if (
                    not is_new_session
                    and "No conversation found" in stderr_str
                ):
                    logger.warning(
                        f"Session {session_id[:8]}... is stale. "
                        "Retrying as new session."
                    )
                    return await self.run_streaming(
                        prompt, system_prompt, session_id,
                        is_new_session=True,
                        progress_callback=progress_callback,
                        cancel_event=cancel_event,
                    )

                logger.error(
                    f"claude exited with code {process.returncode}: "
                    f"{stderr_str[:500]}"
                )
                return ClaudeResponse(
                    text="Hit a snag running that query. Mind trying again?",
                    session_id=session_id,
                    cost_usd=None,
                    duration_ms=None,
                    is_error=True,
                )

            # Parse the accumulated stream-json output.
            response = self._parse_stream_output(raw_lines, session_id)
            return response

        except Exception as exc:
            logger.error(
                f"Failed to run Claude Code streaming: {exc}", exc_info=True,
            )
            return ClaudeResponse(
                text="Something went wrong on my end. Try again in a sec.",
                session_id=session_id,
                cost_usd=None,
                duration_ms=None,
                is_error=True,
            )

    # ------------------------------------------------------------------
    # Streaming helpers
    # ------------------------------------------------------------------

    def _parse_progress_event(self, line: str) -> Optional[str]:
        """Return a user-friendly progress string for a stream-json line."""
        line = line.strip()
        if not line:
            return None
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return None

        if event.get("type") != "assistant":
            return None

        content = event.get("message", {}).get("content", [])
        if not isinstance(content, list):
            return None

        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                name = block.get("name", "")
                if name in self._SKIP_TOOLS:
                    return None
                return self._format_tool_label(
                    name, block.get("input", {}),
                )
        return None

    @staticmethod
    def _format_tool_label(name: str, inputs: dict) -> str:
        """Build a progress label from tool name + input parameters."""
        def _trunc(s: str, n: int = 50) -> str:
            return (s[:n] + "...") if len(s) > n else s

        # -- Core Claude Code tools --
        if name == "Bash":
            cmd = inputs.get("command", "")
            if cmd:
                return f"Running `{_trunc(cmd, 60)}`"
            return "Running command..."
        if name == "Read":
            path = inputs.get("file_path", "")
            if path:
                return f"Reading {path.rsplit('/', 1)[-1]}..."
            return "Reading file..."
        if name == "Grep":
            pat = inputs.get("pattern", "")
            if pat:
                return f"Searching for '{_trunc(pat, 40)}'..."
            return "Searching code..."
        if name == "Glob":
            pat = inputs.get("pattern", "")
            if pat:
                return f"Finding files matching '{_trunc(pat, 40)}'..."
            return "Finding files..."
        if name in ("Write", "Edit"):
            path = inputs.get("file_path", "")
            if path:
                return f"Editing {path.rsplit('/', 1)[-1]}..."
            return "Editing file..."
        if name == "WebSearch":
            q = inputs.get("query", "")
            if q:
                return f"Searching web for '{_trunc(q, 40)}'..."
            return "Searching web..."
        if name == "WebFetch":
            url = inputs.get("url", "")
            if url:
                return f"Fetching {_trunc(url, 50)}..."
            return "Fetching page..."

        # -- MCP tools: extract action from tool name --
        if name.startswith("mcp__atlassian-jira__jira_"):
            action = name.replace("mcp__atlassian-jira__jira_", "")
            return f"Jira: {action.replace('_', ' ')}..."
        if name.startswith("mcp__confluence__confluence_"):
            action = name.replace("mcp__confluence__confluence_", "")
            return f"Confluence: {action.replace('_', ' ')}..."
        if name.startswith("mcp__github__"):
            action = name.replace("mcp__github__", "")
            return f"GitHub (GHE): {action.replace('_', ' ')}..."
        if name.startswith("mcp__github-dotcom__"):
            action = name.replace("mcp__github-dotcom__", "")
            return f"GitHub: {action.replace('_', ' ')}..."
        if name.startswith("mcp__grafana__"):
            action = name.replace("mcp__grafana__", "")
            return f"Grafana: {action.replace('_', ' ')}..."
        if name.startswith("mcp__chrome-devtools__"):
            action = name.replace("mcp__chrome-devtools__", "")
            return f"Chrome: {action.replace('_', ' ')}..."
        if name.startswith("mcp__plugin_claude-mem"):
            action = name.split("__")[-1] if "__" in name else "search"
            return f"Memory: {action.replace('_', ' ')}..."
        if name.startswith("mcp__gmail__"):
            action = name.replace("mcp__gmail__", "")
            return f"Gmail: {action.replace('-', ' ')}..."

        # -- Generic MCP fallback --
        if name.startswith("mcp__"):
            parts = name.split("__")
            if len(parts) >= 3:
                server = parts[1]
                action = parts[2]
                return f"{server}: {action.replace('_', ' ')}..."

        return f"{name}..."

    def _parse_stream_output(
        self, raw_lines: list[bytes], session_id: str,
    ) -> ClaudeResponse:
        """Extract final response from accumulated stream-json lines.

        Each line is an independent JSON object. We look for the last
        assistant message with text content, plus the result event for
        cost / duration metadata.
        """
        cost = None
        duration = None
        resolved_session = session_id
        last_assistant_text = ""

        for raw in raw_lines:
            try:
                event = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue

            etype = event.get("type")

            if etype == "result":
                cost = event.get("cost_usd", cost)
                duration = event.get("duration_ms", duration)
                resolved_session = event.get("session_id", resolved_session)
                continue

            if event.get("session_id"):
                resolved_session = event["session_id"]

            if etype != "assistant":
                continue

            content = event.get("message", {}).get("content", [])
            text_parts = []
            if isinstance(content, str):
                text_parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text_parts.append(block.get("text", ""))
                    elif isinstance(block, str):
                        text_parts.append(block)
            extracted = "\n".join(text_parts).strip()
            if extracted:
                last_assistant_text = extracted

        if not last_assistant_text:
            logger.warning("No text extracted from stream output")
            last_assistant_text = (
                "Processed your message but got no text back. Try rephrasing?"
            )

        return ClaudeResponse(
            text=last_assistant_text,
            session_id=resolved_session,
            cost_usd=cost,
            duration_ms=duration,
            is_error=False,
        )

    def _build_streaming_command(
        self,
        prompt: str,
        system_prompt: str,
        session_id: str,
        is_new_session: bool,
    ) -> list[str]:
        """Like _build_command but with --output-format stream-json."""
        cmd = [
            "claude",
            "-p",
            "--output-format", "stream-json",
            "--verbose",
            "--permission-mode", "bypassPermissions",
            "--system-prompt", system_prompt,
        ]

        if self.read_only:
            cmd.extend(["--disallowedTools"] + DISALLOWED_TOOLS_READ_ONLY)

        if is_new_session:
            cmd.extend(["--session-id", session_id])
        else:
            cmd.extend(["--resume", session_id])

        cmd.append(prompt)
        return cmd

    def _build_command(
        self,
        prompt: str,
        system_prompt: str,
        session_id: str,
        is_new_session: bool,
    ) -> list[str]:
        cmd = [
            "claude",
            "-p",
            "--output-format", "json",
            "--verbose",
            "--permission-mode", "bypassPermissions",
            "--system-prompt", system_prompt,
        ]

        if self.read_only:
            cmd.extend(["--disallowedTools"] + DISALLOWED_TOOLS_READ_ONLY)

        if is_new_session:
            cmd.extend(["--session-id", session_id])
        else:
            cmd.extend(["--resume", session_id])

        cmd.append(prompt)
        return cmd

    def _build_env(self) -> dict[str, str]:
        """Build environment for the subprocess, removing the nesting guard."""
        env = os.environ.copy()
        # Remove the guard that prevents nested Claude Code sessions
        env.pop("CLAUDECODE", None)
        return env

    def _parse_output(self, stdout: str, session_id: str) -> ClaudeResponse:
        """Parse JSON output from claude -p --output-format json."""
        if not stdout:
            return ClaudeResponse(
                text="Got an empty response. Try rephrasing?",
                session_id=session_id,
                cost_usd=None,
                duration_ms=None,
                is_error=True,
            )

        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            logger.warning("Non-JSON output from claude, treating as plain text")
            return ClaudeResponse(
                text=stdout,
                session_id=session_id,
                cost_usd=None,
                duration_ms=None,
                is_error=False,
            )

        # claude -p --output-format json returns an array of message objects:
        # [{"type":"assistant","message":{"role":"assistant","content":[...]},...}, ...]
        # We need to extract text from the last assistant message.
        if isinstance(data, list):
            return self._parse_message_array(data, session_id)

        # Single object fallback
        result_text = data.get("result", "") or data.get("text", "") or str(data)
        return ClaudeResponse(
            text=result_text,
            session_id=data.get("session_id", session_id),
            cost_usd=data.get("cost_usd"),
            duration_ms=data.get("duration_ms"),
            is_error=False,
        )

    def _parse_message_array(self, messages: list, session_id: str) -> ClaudeResponse:
        """Parse the array format from `claude -p --output-format json`.

        Only extracts text from the LAST assistant message, ignoring
        intermediate "thinking out loud" messages generated between tool calls.
        """
        cost = None
        duration = None
        resolved_session = session_id
        last_assistant_text = ""

        for msg in messages:
            if not isinstance(msg, dict):
                continue

            if msg.get("cost_usd") is not None:
                cost = msg["cost_usd"]
            if msg.get("duration_ms") is not None:
                duration = msg["duration_ms"]
            if msg.get("session_id"):
                resolved_session = msg["session_id"]

            if msg.get("type") != "assistant":
                continue

            # Extract text from this assistant message
            message_obj = msg.get("message", {})
            content = message_obj.get("content", [])
            text_parts = []

            if isinstance(content, str):
                text_parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text_parts.append(block.get("text", ""))
                    elif isinstance(block, str):
                        text_parts.append(block)

            extracted = "\n".join(text_parts).strip()
            if extracted:
                # Overwrite each time so we keep only the LAST one
                last_assistant_text = extracted

        if not last_assistant_text:
            logger.warning(f"No text extracted from {len(messages)} messages")
            last_assistant_text = "Processed your message but got no text back. Try rephrasing?"

        return ClaudeResponse(
            text=last_assistant_text,
            session_id=resolved_session,
            cost_usd=cost,
            duration_ms=duration,
            is_error=False,
        )
