"""Slack event handlers and bot lifecycle management."""

import asyncio
import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

import aiohttp
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from ic_digital_twin.claude_runner import ClaudeCodeRunner
from ic_digital_twin.config import Config
from ic_digital_twin.personality import PersonalityGenerator
from ic_digital_twin.session_manager import SessionManager

logger = logging.getLogger("ic_digital_twin.bot")

MENTION_PATTERN = re.compile(r"<@([A-Z0-9]+)>")
RECOVERY_LOOKBACK_SECONDS = 70 * 60  # 70 minutes
# Prefix used by cron_trigger_triage.sh to bypass the self-message guard.
# The bot normally ignores its own messages, but cron posts using BOT_TOKEN
# so we need an escape hatch for scheduled triggers.
CRON_TRIGGER_PREFIX = "[CRON_TRIGGER]"


class Bot:
    """Main bot: listens to Slack events, delegates to Claude Code, posts replies."""

    def __init__(self, config: Config):
        self.config = config
        self.app = AsyncApp(token=config.slack.bot_token.get_secret_value())
        self.bot_user_id: str | None = None

        self.personality = PersonalityGenerator(config.personality)
        self.runner = ClaudeCodeRunner(config.claude_code, read_only=config.personality.read_only)
        self.sessions = SessionManager(
            storage_path=Path.home() / f".{config.personality.name.lower()}" / "sessions.json",
            ttl_hours=48,
        )
        # Missed message recovery: track last processed message timestamp
        bot_name_lower = config.personality.name.lower()
        self._last_seen_path = Path.cwd() / f".{bot_name_lower}.last_seen"

        # Track recently handled events to prevent double-responding
        # when both app_mention and message handlers fire for the same event.
        self._handled_events: set[str] = set()
        self._dedup_lock = asyncio.Lock()
        # Cache user_id -> display_name to avoid repeated API calls
        self._user_name_cache: dict[str, str] = {}

        # Progress streaming state.
        # Maps thread_ts -> {ts, channel, last_update, text}
        self._progress: dict[str, dict] = {}
        _PROGRESS_THROTTLE = 4.0  # seconds between edits
        self._progress_throttle = _PROGRESS_THROTTLE

        # Active processing tasks for interrupt detection.
        # Maps thread_ts -> asyncio.Event (set to cancel the subprocess).
        self._active_cancels: dict[str, asyncio.Event] = {}

        self._register_handlers()

    async def _resolve_user_name(self, user_id: str) -> str:
        """Resolve a Slack user ID to a display name, with caching."""
        if user_id in self._user_name_cache:
            return self._user_name_cache[user_id]
        try:
            result = await self.app.client.users_info(user=user_id)
            user = result.get("user", {})
            profile = user.get("profile", {})
            name = (
                profile.get("display_name")
                or profile.get("real_name")
                or user.get("name", user_id)
            )
            self._user_name_cache[user_id] = name
            return name
        except Exception:
            return user_id

    async def _resolve_mentions(self, text: str) -> str:
        """Resolve all @mentions (including the bot's own) to @display_name."""
        async def replace_mention(match: re.Match) -> str:
            user_id = match.group(1)
            name = await self._resolve_user_name(user_id)
            return f"@{name}"

        # re.sub doesn't support async, so collect matches and replace manually
        result = text
        for match in reversed(list(MENTION_PATTERN.finditer(text))):
            replacement = await replace_mention(match)
            result = result[:match.start()] + replacement + result[match.end():]
        return result.strip()

    @staticmethod
    def _escape_slack_angles(text: str) -> str:
        """Escape bare < that aren't valid Slack special syntax.

        Slack treats <...> as special tokens (mentions, channels, links).
        Unrecognized patterns like <thinking> get silently swallowed,
        truncating the visible message. This escapes bare < to &lt; while
        preserving valid Slack syntax (<@U...>, <#C...>, <!...>, <https://...>).
        """
        return re.sub(r"<(?![@#!]|https?://|mailto:)", "&lt;", text)

    def _unresolve_mentions(self, text: str) -> str:
        """Convert @display_name back to <@USER_ID> so Slack renders real mentions."""
        reverse = {}
        for user_id, name in self._user_name_cache.items():
            if user_id != self.bot_user_id:
                reverse[name.lower()] = user_id

        if not reverse:
            return text

        result = text
        for name in sorted(reverse, key=len, reverse=True):
            user_id = reverse[name]
            result = re.sub(
                rf"@{re.escape(name)}\b",
                f"<@{user_id}>",
                result,
                flags=re.IGNORECASE,
            )
        return result

    async def _is_duplicate(self, event: dict) -> bool:
        """Check if this event was already handled. Returns True if duplicate."""
        # Use message ts (not event_ts) as the dedup key. Slack fires both
        # app_mention and message events for the same message with different
        # event_ts values, but the message ts is always the same.
        event_ts = event.get("ts") or event.get("event_ts", "")
        event_type = event.get("type", "unknown")
        logger.debug(f"[DEDUP] type={event_type} ts={event_ts} event_ts={event.get('event_ts')} client_msg_id={event.get('client_msg_id')}")
        async with self._dedup_lock:
            if event_ts in self._handled_events:
                logger.debug(f"[DEDUP] HIT ts={event_ts} type={event_type}")
                return True
            self._handled_events.add(event_ts)
            logger.debug(f"[DEDUP] MISS ts={event_ts} type={event_type} (added to set, size={len(self._handled_events)})")
            # Keep the set from growing unbounded
            if len(self._handled_events) > 200:
                self._handled_events = set(list(self._handled_events)[-100:])
            return False

    def _mentions_bot(self, text: str) -> bool:
        """Check if the message text contains an @mention of this bot."""
        return self.bot_user_id is not None and f"<@{self.bot_user_id}>" in text

    def _register_handlers(self) -> None:
        @self.app.event("app_mention")
        async def handle_mention(event, say, ack):
            logger.info(f"[EVENT] app_mention: user={event.get('user')} channel={event.get('channel')} text={event.get('text', '')[:50]}")
            await ack()
            await self._handle_message(event, say)

        @self.app.event("message")
        async def handle_message(event, say, ack):
            logger.info(f"[EVENT] message: type={event.get('type')} channel_type={event.get('channel_type')} subtype={event.get('subtype')} bot_id={event.get('bot_id')} text={event.get('text', '')[:50]}")
            await ack()
            channel_type = event.get("channel_type")
            if channel_type in ("im", "mpim"):
                subtype = event.get("subtype")
                if event.get("bot_id") or (subtype and subtype != "file_share"):
                    logger.info(f"[SKIP] Bot message or system subtype ({subtype}), ignoring")
                    return
                # In group DMs (mpim), only respond when @mentioned.
                if channel_type == "mpim":
                    if not self._mentions_bot(event.get("text", "")):
                        logger.info("[SKIP] mpim message without @mention, ignoring")
                        return
                await self._handle_message(event, say)

        # Catch-all for debugging: log any unhandled events
        @self.app.middleware
        async def log_all_events(body, next):
            event_type = body.get("event", {}).get("type", "unknown")
            logger.debug(f"[MIDDLEWARE] Received event type: {event_type}")
            await next()

    # MIME prefixes that Claude Code cannot meaningfully process
    _SKIP_MIME_PREFIXES = ("video/", "audio/")
    # MIME types/prefixes where Claude Code's Read tool should open the file (binary/multimodal)
    _PATH_BASED_MIMETYPES = ("image/", "application/pdf")
    # Max size for inlining text file content directly into the prompt (50KB)
    _INLINE_TEXT_MAX_BYTES = 50 * 1024
    # Max download size to prevent OOM on large files (50MB)
    _MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
    _SLACK_FILES_DIR = "/tmp/slack_files"
    _FILE_TTL_HOURS = 24

    async def _get_http_session(self) -> aiohttp.ClientSession:
        """Return a reusable aiohttp session, creating one if needed."""
        if not hasattr(self, "_http_session") or self._http_session.closed:
            token = self.config.slack.bot_token.get_secret_value()
            self._http_session = aiohttp.ClientSession(
                headers={"Authorization": f"Bearer {token}"}
            )
        return self._http_session

    async def _download_slack_file(self, file_info: dict) -> str | None:
        """Download a Slack file to a local temp path and return the path.

        Downloads any file that Claude Code can process (images, PDFs, text, code).
        Skips video/audio and files exceeding _MAX_DOWNLOAD_BYTES.
        """
        url = file_info.get("url_private_download") or file_info.get("url_private")
        if not url:
            logger.warning(f"Slack file {file_info.get('name')} has no download URL")
            return None

        mimetype = file_info.get("mimetype", "")
        if any(mimetype.startswith(prefix) for prefix in self._SKIP_MIME_PREFIXES):
            return None

        file_id = file_info.get("id", "unknown")
        raw_name = file_info.get("name", "file")
        # Sanitize filename to prevent path traversal
        safe_name = os.path.basename(raw_name).replace("\x00", "")
        local_path = os.path.join(self._SLACK_FILES_DIR, f"{file_id}_{safe_name}")

        # Skip re-download if already cached
        if os.path.exists(local_path):
            return local_path

        # Check file size from Slack metadata before downloading
        file_size = file_info.get("size", 0)
        if file_size and file_size > self._MAX_DOWNLOAD_BYTES:
            logger.warning(
                f"Skipping Slack file {safe_name}: {file_size} bytes exceeds "
                f"{self._MAX_DOWNLOAD_BYTES} byte limit"
            )
            return None

        os.makedirs(self._SLACK_FILES_DIR, exist_ok=True)

        try:
            session = await self._get_http_session()
            async with session.get(url) as resp:
                if resp.status == 403:
                    logger.error(
                        f"403 downloading Slack file {safe_name}. "
                        "The bot token likely needs the 'files:read' scope. "
                        "Add it at api.slack.com > OAuth & Permissions > Bot Token Scopes, "
                        "then reinstall the app."
                    )
                    return None
                if resp.status != 200:
                    logger.warning(
                        f"Failed to download Slack file {safe_name}: HTTP {resp.status}"
                    )
                    return None
                # Also check Content-Length header as a fallback size guard
                content_length = resp.headers.get("Content-Length")
                if content_length and int(content_length) > self._MAX_DOWNLOAD_BYTES:
                    logger.warning(
                        f"Skipping Slack file {safe_name}: Content-Length "
                        f"{content_length} exceeds {self._MAX_DOWNLOAD_BYTES} byte limit"
                    )
                    return None
                data = await resp.read()
                with open(local_path, "wb") as f:
                    f.write(data)
            logger.info(f"Downloaded Slack file: {safe_name} -> {local_path}")
            return local_path
        except Exception as e:
            logger.warning(f"Error downloading Slack file {safe_name}: {e}")
            return None

    async def _extract_message_text(self, msg: dict) -> str:
        """Extract all text content from a Slack message, including attachments and blocks.

        For image file attachments, downloads the file and includes the local path
        so Claude Code can read it with its Read tool.
        """
        parts = []

        # Primary text field
        text = msg.get("text", "").strip()
        if text:
            parts.append(text)

        # Attachments (forwarded messages, link unfurls, bot attachments)
        for att in msg.get("attachments", []):
            if att.get("pretext"):
                parts.append(att["pretext"])
            if att.get("text"):
                parts.append(att["text"])
            if att.get("fallback") and not att.get("text"):
                parts.append(att["fallback"])
            # Forwarded messages have author_name
            author = att.get("author_name", "")
            if author and att.get("text"):
                # Replace the raw text with attributed version
                parts[-1] = f"[Forwarded from {author}]: {att['text']}"

        # Rich text blocks (Block Kit)
        for block in msg.get("blocks", []):
            if block.get("type") == "rich_text":
                for element in block.get("elements", []):
                    if element.get("type") == "rich_text_quote":
                        quote_parts = []
                        for el in element.get("elements", []):
                            if el.get("type") == "text":
                                quote_parts.append(el.get("text", ""))
                        if quote_parts:
                            parts.append(f"[Quoted]: {''.join(quote_parts)}")

        # Files: download and process attachments for Claude Code
        for f in msg.get("files", []):
            name = f.get("name", "unnamed")
            title = f.get("title", "")
            display_name = title or name
            mimetype = f.get("mimetype", "")
            local_path = await self._download_slack_file(f)
            if not local_path:
                parts.append(f"[File: {display_name}]")
            elif any(mimetype.startswith(p) for p in self._PATH_BASED_MIMETYPES):
                # Binary files (images, PDFs): pass path for Claude Code's Read tool
                tag = "Image" if mimetype.startswith("image/") else "PDF"
                parts.append(f"[{tag}: {display_name}, path: {local_path}]")
            else:
                # Text-based files (code, CSV, JSON, etc.): inline the content directly
                try:
                    file_size = os.path.getsize(local_path)
                    if file_size <= self._INLINE_TEXT_MAX_BYTES:
                        with open(local_path, encoding="utf-8", errors="replace") as tf:
                            content = tf.read()
                        parts.append(f"[File: {display_name}]\n```\n{content}\n```")
                    else:
                        # Too large to inline, let Claude Code read it
                        parts.append(f"[File: {display_name}, path: {local_path}]")
                except Exception:
                    parts.append(f"[File: {display_name}, path: {local_path}]")

        return "\n".join(parts)

    async def _fetch_thread_context(self, channel: str, thread_ts: str) -> str:
        """Fetch previous messages in a Slack thread for context."""
        try:
            result = await self.app.client.conversations_replies(
                channel=channel,
                ts=thread_ts,
                limit=42,
            )
            messages = result.get("messages", [])
            if len(messages) <= 1:
                return ""

            context_lines = []
            for msg in messages[:-1]:  # Exclude the triggering message (last one)
                user_id = msg.get("user", "unknown")
                raw_text = await self._extract_message_text(msg)
                full_text = await self._resolve_mentions(raw_text)
                if full_text:
                    if user_id == self.bot_user_id:
                        prefix = self.config.personality.name
                    else:
                        prefix = await self._resolve_user_name(user_id)
                    context_lines.append(f"{prefix}: {full_text}")

            if not context_lines:
                return ""

            return "Previous messages in this thread:\n" + "\n".join(context_lines)
        except Exception as e:
            logger.warning(f"Failed to fetch thread context: {e}")
            return ""

    async def _fetch_channel_context(self, channel: str, before_ts: str) -> str:
        """Fetch recent messages in the channel before the current message."""
        try:
            result = await self.app.client.conversations_history(
                channel=channel,
                latest=before_ts,
                limit=42,
                inclusive=False,
            )
            messages = result.get("messages", [])
            if not messages:
                return ""

            context_lines = []
            for msg in reversed(messages):  # API returns newest first, reverse for chronological
                if msg.get("subtype"):
                    continue
                user_id = msg.get("user", "unknown")
                raw_text = await self._extract_message_text(msg)
                full_text = await self._resolve_mentions(raw_text)
                if full_text:
                    if user_id == self.bot_user_id:
                        prefix = self.config.personality.name
                    else:
                        prefix = await self._resolve_user_name(user_id)
                    context_lines.append(f"{prefix}: {full_text}")

            if not context_lines:
                return ""

            return "Recent messages in this conversation:\n" + "\n".join(context_lines)
        except Exception as e:
            logger.warning(f"Failed to fetch channel context: {e}")
            return ""

    # ------------------------------------------------------------------
    # Progress message helpers
    # ------------------------------------------------------------------

    async def _post_progress(self, channel: str, thread_ts: str, text: str) -> str:
        """Post an initial progress message and track it for later editing."""
        result = await self.app.client.chat_postMessage(
            channel=channel, text=f"⏳ {text}", thread_ts=thread_ts,
        )
        msg_ts = result["ts"]
        self._progress[thread_ts] = {
            "ts": msg_ts, "channel": channel,
            "last_update": time.time(), "text": text,
        }
        return msg_ts

    async def _update_progress(
        self, thread_ts: str, text: str, force: bool = False,
    ) -> None:
        """Edit the progress message (throttled unless force=True)."""
        info = self._progress.get(thread_ts)
        if not info:
            return
        now = time.time()
        if not force:
            if now - info["last_update"] < self._progress_throttle:
                return
            if info["text"] == text:
                return
        try:
            await self.app.client.chat_update(
                channel=info["channel"], ts=info["ts"], text=f"⏳ {text}",
            )
            info["last_update"] = now
            info["text"] = text
        except Exception as exc:
            logger.debug(f"Progress update failed: {exc}")

    async def _finalize_progress(self, thread_ts: str, final_text: str) -> None:
        """Replace the progress message with the final response."""
        info = self._progress.pop(thread_ts, None)
        if not info:
            return
        try:
            await self.app.client.chat_update(
                channel=info["channel"], ts=info["ts"], text=final_text,
            )
        except Exception as exc:
            logger.warning(f"Failed to finalize progress message: {exc}")
            # Fallback: post as a new message
            try:
                await self.app.client.chat_postMessage(
                    channel=info["channel"], text=final_text,
                    thread_ts=thread_ts,
                )
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Reaction helpers
    # ------------------------------------------------------------------

    async def _add_reaction(self, channel: str, ts: str, name: str) -> None:
        try:
            await self.app.client.reactions_add(
                channel=channel, timestamp=ts, name=name,
            )
        except Exception:
            pass

    async def _remove_reaction(self, channel: str, ts: str, name: str) -> None:
        try:
            await self.app.client.reactions_remove(
                channel=channel, timestamp=ts, name=name,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Thread interrupt monitor
    # ------------------------------------------------------------------

    async def _interrupt_monitor(
        self, channel: str, thread_ts: str, after_ts: str,
        cancel_event: asyncio.Event,
    ) -> Optional[str]:
        """Poll for new user messages in the thread. Returns interrupt text
        if found, otherwise None. Sets cancel_event to kill the subprocess."""
        while not cancel_event.is_set():
            await asyncio.sleep(2.5)
            try:
                result = await self.app.client.conversations_replies(
                    channel=channel, ts=thread_ts, oldest=after_ts, limit=5,
                )
                for msg in result.get("messages", []):
                    if msg.get("ts") == after_ts:
                        continue
                    if msg.get("user") == self.bot_user_id:
                        continue
                    if msg.get("subtype"):
                        continue
                    # Found an interrupt message. Mark it as handled to
                    # prevent double-processing by _handle_message.
                    interrupt_ts = msg.get("ts", "")
                    async with self._dedup_lock:
                        self._handled_events.add(interrupt_ts)
                    raw = await self._extract_message_text(msg)
                    text = await self._resolve_mentions(raw)
                    logger.info(f"[INTERRUPT] {text[:60]}")
                    cancel_event.set()
                    return text
            except Exception as exc:
                logger.debug(f"Interrupt poll error: {exc}")
        return None

    # ------------------------------------------------------------------
    # Main message handler
    # ------------------------------------------------------------------

    async def _handle_message(self, event: dict, say) -> None:
        """Core flow: extract text -> fetch thread context -> run Claude Code -> reply."""
        if await self._is_duplicate(event):
            logger.info("[SKIP] Duplicate event, already being handled")
            return

        thread_ts = event.get("thread_ts") or event.get("ts")
        try:
            user = event.get("user")
            channel = event.get("channel")

            if user == self.bot_user_id:
                # Allow cron-triggered messages through (posted by cron_trigger_triage.sh)
                if not event.get("text", "").startswith(CRON_TRIGGER_PREFIX):
                    return
                logger.info(f"[CRON] Self-trigger allowed: {event.get('text', '')[:80]}")

            # Extract full text including attachments/forwarded messages
            raw_text = await self._extract_message_text(event)
            text = await self._resolve_mentions(raw_text)
            if not text:
                return

            logger.info(f"Message from {user} in {channel}: {text[:80]}")

            # Fetch context: thread replies if in a thread, channel history if top-level
            context = ""
            if event.get("thread_ts"):
                context = await self._fetch_thread_context(channel, thread_ts)
                if context:
                    logger.info(f"Fetched thread context ({context.count(chr(10))+1} messages)")
            else:
                context = await self._fetch_channel_context(channel, event.get("ts", ""))
                if context:
                    logger.info(f"Fetched channel context ({context.count(chr(10))+1} messages)")

            # Resolve Claude Code session for this thread
            session_id, is_new = await self.sessions.get_or_create_session(
                channel_id=channel, thread_ts=thread_ts
            )

            # Build prompt with context and sender attribution
            sender_name = await self._resolve_user_name(user)
            if context:
                full_prompt = f"{context}\n\nCurrent message from {sender_name}: {text}"
            else:
                full_prompt = f"{sender_name}: {text}"

            # Generate system prompt
            system_prompt = self.personality.generate_system_prompt()

            # -- Streaming progress + interrupt support --
            event_ts = event.get("ts", "")
            cancel_event = asyncio.Event()
            self._active_cancels[thread_ts] = cancel_event
            monitor: asyncio.Task | None = None

            # Add hourglass reaction immediately. Progress message is
            # deferred until the first tool_use event to avoid a useless
            # "Thinking..." placeholder.
            await self._add_reaction(channel, event_ts, "hourglass_flowing_sand")

            async def _on_progress(text: str):
                if thread_ts not in self._progress:
                    await self._post_progress(channel, thread_ts, text)
                else:
                    await self._update_progress(thread_ts, text)

            try:
                # Start interrupt monitor in the background.
                monitor = asyncio.create_task(
                    self._interrupt_monitor(
                        channel, thread_ts, event_ts, cancel_event,
                    )
                )

                response = await self.runner.run_streaming(
                    prompt=full_prompt,
                    system_prompt=system_prompt,
                    session_id=session_id,
                    is_new_session=is_new,
                    progress_callback=_on_progress,
                    cancel_event=cancel_event,
                )

                # Check if the monitor caught an interrupt.
                interrupt_text: str | None = None
                if cancel_event.is_set():
                    try:
                        interrupt_text = await asyncio.wait_for(
                            monitor, timeout=0.5,
                        )
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        pass
                    monitor = None  # Already awaited.

                if interrupt_text:
                    # Restart with the user's correction (one retry max).
                    await self._update_progress(
                        thread_ts, "Got it, restarting...", force=True,
                    )

                    corrected_prompt = (
                        f"{full_prompt}\n\n"
                        f"[User sent a correction while processing]: "
                        f"{interrupt_text}\n"
                        f"Adjust your response based on this new information."
                    )

                    retry_cancel = asyncio.Event()
                    self._active_cancels[thread_ts] = retry_cancel

                    # No interrupt monitor on the retry to prevent
                    # unbounded nested restarts.
                    response = await self.runner.run_streaming(
                        prompt=corrected_prompt,
                        system_prompt=system_prompt,
                        session_id=session_id,
                        is_new_session=False,
                        progress_callback=_on_progress,
                        cancel_event=retry_cancel,
                    )

                # Format final reply.
                reply_text = self._escape_slack_angles(
                    self._unresolve_mentions(response.text)
                )

                if thread_ts in self._progress:
                    await self._finalize_progress(thread_ts, reply_text)
                else:
                    await say(text=reply_text, thread_ts=thread_ts)

                await self._remove_reaction(
                    channel, event_ts, "hourglass_flowing_sand",
                )
                await self._add_reaction(channel, event_ts, "white_check_mark")
                self._save_last_seen(event_ts)

                if response.cost_usd is not None:
                    logger.info(
                        f"Replied in {channel}/{thread_ts} "
                        f"(${response.cost_usd:.4f}, {response.duration_ms}ms)"
                    )
                else:
                    logger.info(
                        f"Replied in {channel}/{thread_ts} "
                        f"({len(reply_text)} chars)"
                    )

            finally:
                # Clean up all streaming state regardless of success/failure.
                self._active_cancels.pop(thread_ts, None)
                self._progress.pop(thread_ts, None)
                if monitor is not None and not monitor.done():
                    monitor.cancel()

        except Exception as e:
            logger.error(f"Error handling message: {e}", exc_info=True)
            # Clean up hourglass reaction on error.
            await self._remove_reaction(
                channel, event_ts, "hourglass_flowing_sand",
            )
            try:
                await say(
                    text="Hit an error on that one. Mind trying again?",
                    thread_ts=thread_ts,
                )
            except Exception:
                logger.error("Failed to send error reply", exc_info=True)

    def _save_last_seen(self, ts: str) -> None:
        """Persist the latest processed message timestamp to disk."""
        if ts:
            try:
                self._last_seen_path.write_text(ts)
            except OSError:
                pass

    def _load_last_seen(self) -> str | None:
        """Load the last processed message timestamp from disk."""
        try:
            return self._last_seen_path.read_text().strip() or None
        except OSError:
            return None

    async def _recover_missed_messages(self) -> None:
        """Scan channels for @mentions that arrived while offline."""
        last_seen = self._load_last_seen()
        now = time.time()

        if last_seen:
            oldest = last_seen
            gap_seconds = now - float(last_seen)
        else:
            # No last_seen file, use the lookback window from now
            oldest = str(now - RECOVERY_LOOKBACK_SECONDS)
            gap_seconds = RECOVERY_LOOKBACK_SECONDS

        if gap_seconds < 30:
            logger.info("Last seen <30s ago, skipping recovery")
            return

        if gap_seconds > RECOVERY_LOOKBACK_SECONDS:
            oldest = str(now - RECOVERY_LOOKBACK_SECONDS)
            logger.info(f"Last seen {gap_seconds/60:.0f}m ago, capping lookback to 70m")

        logger.info(f"Recovering missed messages since {oldest}")

        try:
            result = await self.app.client.conversations_list(
                types="mpim,im,public_channel,private_channel",
                limit=200,
            )
            channels = result.get("channels", [])
        except Exception as e:
            logger.warning(f"Failed to list channels for recovery: {e}")
            return

        missed = []
        for ch in channels:
            if not ch.get("is_member", True):
                continue
            channel_id = ch["id"]
            try:
                history = await self.app.client.conversations_history(
                    channel=channel_id,
                    oldest=oldest,
                    limit=50,
                )
                for msg in history.get("messages", []):
                    if msg.get("subtype") or msg.get("bot_id"):
                        continue
                    text = msg.get("text", "")
                    if self.bot_user_id and f"<@{self.bot_user_id}>" in text:
                        missed.append((channel_id, msg))
            except Exception:
                # No access to this channel, skip
                continue

        if not missed:
            logger.info("No missed messages found")
            return

        logger.info(f"Found {len(missed)} missed message(s), processing...")
        for channel_id, msg in missed:
            ts = msg.get("ts", "")
            # Mark as handled so live handlers don't double-process
            async with self._dedup_lock:
                self._handled_events.add(ts)

            thread_ts = msg.get("thread_ts") or ts
            try:
                user = msg.get("user", "unknown")
                raw_text = await self._extract_message_text(msg)
                text = await self._resolve_mentions(raw_text)
                if not text:
                    continue

                logger.info(f"[RECOVERY] Processing missed message from {user} in {channel_id}: {text[:80]}")

                sender_name = await self._resolve_user_name(user)
                full_prompt = f"{sender_name}: {text}"
                system_prompt = self.personality.generate_system_prompt()

                session_id, is_new = await self.sessions.get_or_create_session(
                    channel_id=channel_id, thread_ts=thread_ts,
                )

                response = await self.runner.run(
                    prompt=full_prompt,
                    system_prompt=system_prompt,
                    session_id=session_id,
                    is_new_session=is_new,
                )

                reply_text = self._escape_slack_angles(
                    self._unresolve_mentions(response.text)
                )

                await self.app.client.chat_postMessage(
                    channel=channel_id,
                    text=reply_text,
                    thread_ts=thread_ts,
                )
                self._save_last_seen(ts)
                logger.info(f"[RECOVERY] Replied to missed message in {channel_id}/{thread_ts}")

            except Exception as e:
                logger.error(f"[RECOVERY] Failed to process missed message: {e}", exc_info=True)

    async def start(self) -> None:
        """Start the bot with Socket Mode and background cleanup."""
        try:
            auth = await self.app.client.auth_test()
            self.bot_user_id = auth["user_id"]
            logger.info(f"Authenticated as {auth.get('user', 'unknown')} ({self.bot_user_id})")
        except Exception as e:
            logger.error(f"Slack auth failed: {e}")
            raise

        await self._recover_missed_messages()

        handler = AsyncSocketModeHandler(
            app=self.app,
            app_token=self.config.slack.app_token.get_secret_value(),
        )

        cleanup_task = asyncio.create_task(self._cleanup_loop())

        logger.info(f"{self.config.personality.name} is online. Listening for events...")
        try:
            await handler.start_async()
        finally:
            cleanup_task.cancel()
            if hasattr(self, "_http_session") and not self._http_session.closed:
                await self._http_session.close()

    async def _cleanup_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(3600)
                await self.sessions.cleanup_stale()
                self._cleanup_slack_files()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Cleanup error: {e}", exc_info=True)

    def _cleanup_slack_files(self) -> None:
        """Delete downloaded Slack files older than _FILE_TTL_HOURS.

        Note: there is a theoretical race where a file could be deleted while
        Claude Code is reading it, but the 24h TTL makes this extremely unlikely
        since Claude Code invocations complete within minutes.
        """
        if not os.path.isdir(self._SLACK_FILES_DIR):
            return
        cutoff = time.time() - self._FILE_TTL_HOURS * 3600
        removed = 0
        for name in os.listdir(self._SLACK_FILES_DIR):
            path = os.path.join(self._SLACK_FILES_DIR, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
                    removed += 1
            except OSError:
                continue
        if removed:
            logger.info(f"Cleaned up {removed} expired Slack file(s) from {self._SLACK_FILES_DIR}")
