"""Maps Slack threads to Claude Code session IDs for conversation continuity."""

import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger("ic_digital_twin.sessions")


class SessionManager:
    """Persists Slack thread -> Claude Code session ID mappings to a JSON file.

    Each Slack thread gets a unique Claude Code session UUID. First message
    in a thread creates a new session. Follow-up messages reuse the same
    session via `claude --resume <session-id>`.
    """

    def __init__(self, storage_path: Path, ttl_hours: int = 48):
        self.storage_path = storage_path
        self.ttl = timedelta(hours=ttl_hours)
        self._sessions: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._load()

    def _load(self) -> None:
        if self.storage_path.exists():
            try:
                raw = json.loads(self.storage_path.read_text())
                self._sessions = raw
                logger.info(f"Loaded {len(self._sessions)} session mappings")
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"Failed to load sessions file, starting fresh: {e}")
                self._sessions = {}
        else:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)

    def _save(self) -> None:
        try:
            self.storage_path.write_text(json.dumps(self._sessions, indent=2))
        except OSError as e:
            logger.error(f"Failed to persist sessions: {e}")

    @staticmethod
    def _make_key(channel_id: str, thread_ts: str) -> str:
        return f"{channel_id}:{thread_ts}"

    async def get_or_create_session(
        self, channel_id: str, thread_ts: str
    ) -> tuple[str, bool]:
        """Get existing session ID for a thread, or create a new one.

        Returns (session_uuid, is_new).
        """
        key = self._make_key(channel_id, thread_ts)

        async with self._lock:
            entry = self._sessions.get(key)
            if entry is not None:
                entry["last_accessed"] = datetime.now().isoformat()
                self._save()
                return entry["session_id"], False

            session_id = str(uuid.uuid4())
            self._sessions[key] = {
                "session_id": session_id,
                "channel_id": channel_id,
                "thread_ts": thread_ts,
                "created": datetime.now().isoformat(),
                "last_accessed": datetime.now().isoformat(),
            }
            self._save()
            logger.info(f"New session {session_id[:8]}... for thread {key}")
            return session_id, True

    async def cleanup_stale(self) -> int:
        """Remove sessions older than TTL. Returns count removed."""
        now = datetime.now()
        async with self._lock:
            stale_keys = []
            for key, entry in self._sessions.items():
                last = datetime.fromisoformat(entry["last_accessed"])
                if now - last > self.ttl:
                    stale_keys.append(key)

            for key in stale_keys:
                self._sessions.pop(key)

            if stale_keys:
                self._save()
                logger.info(f"Cleaned up {len(stale_keys)} stale sessions")

            return len(stale_keys)
