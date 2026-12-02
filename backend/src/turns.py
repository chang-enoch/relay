"""Server-managed speaking turns: one shared team speaker at a time with a FIFO next-turn queue.

The floor is plain data so it can live outside the process. MemoryFloors keeps it in this
process (local development, tests); RedisFloors keeps it in Redis, so every backend instance
sees one floor per room. Changes run under a per-room lock (a Redis lock across instances).

The transcription stream for a turn (Turn.stt) stays on the instance whose websocket carries
that speaker's audio. Private Ask Relay turns never take the floor and are only ever local.
"""

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .db import new_id

# A speaker's instance refreshes this while their audio arrives. If the instance dies, the
# floor frees itself after this long instead of staying taken forever.
SPEAKER_TTL_MS = 30_000
SPEAKER_REFRESH_S = 5.0
FLOOR_LOCK_TIMEOUT_S = 5.0  # a lock held by an instance that died expires after this
FLOOR_KEY_TTL_S = 86_400


@dataclass
class Turn:
    """A turn being transcribed on this instance."""
    id: str
    participant_id: str
    mode: str  # 'team' or 'ask'
    stt: Any = None
    start_task: Any = None


@dataclass
class Floor:
    speaker: dict | None = None  # {"participant_id", "turn_id"}
    queue: list[str] = field(default_factory=list)

    def request(self, pid: str) -> None:
        """Join the line, unless already speaking or waiting. grant_next() hands out the floor."""
        if not self.is_speaker(pid) and pid not in self.queue:
            self.queue.append(pid)

    def cancel(self, pid: str) -> None:
        if pid in self.queue:
            self.queue.remove(pid)

    def release(self, pid: str) -> str | None:
        """End pid's turn if they hold the floor. Returns the ended turn id."""
        if self.is_speaker(pid):
            ended, self.speaker = self.speaker["turn_id"], None
            return ended
        return None

    def grant_next(self) -> dict | None:
        """If the floor is free, give it to the first in line. Returns the new speaker."""
        if self.speaker is None and self.queue:
            self.speaker = {"participant_id": self.queue.pop(0), "turn_id": new_id("turn")}
            return self.speaker
        return None

    def is_speaker(self, pid: str) -> bool:
        return self.speaker is not None and self.speaker["participant_id"] == pid

    def involves(self, pid: str) -> bool:
        return self.is_speaker(pid) or pid in self.queue

    def public(self) -> dict:
        return {"speaker": dict(self.speaker) if self.speaker else None, "queue": list(self.queue)}

    def dumps(self) -> str:
        return json.dumps(self.public())

    @classmethod
    def loads(cls, raw: str | bytes | None) -> "Floor":
        if not raw:
            return cls()
        data = json.loads(raw)
        return cls(data.get("speaker"), data.get("queue") or [])


Change = Callable[[Floor], Any]


class MemoryFloors:
    """Floors for a single process. Changes are synchronous, so they never interleave."""

    def __init__(self) -> None:
        self.floors: dict[str, Floor] = {}

    async def get(self, session_id: str) -> Floor:
        return self.floors.get(session_id) or Floor()

    async def update(self, session_id: str, change: Change) -> tuple[Any, dict]:
        floor = self.floors.setdefault(session_id, Floor())
        return change(floor), floor.public()

    def touch(self, session_id: str) -> None:
        pass

    async def drop(self, session_id: str) -> None:
        self.floors.pop(session_id, None)


class RedisFloors:
    """Floors shared by every instance: a JSON value per room, changed under a Redis lock.

    relay:floor:{sid}        the floor (speaker + queue)
    relay:floor:{sid}:alive  the speaker's turn id, expiring unless their instance refreshes it
    relay:floor:{sid}:lock   SET NX PX lock with a random token (redis-py Lock)
    """

    def __init__(self, redis) -> None:
        self.redis = redis
        self._touched: dict[str, float] = {}
        self._tasks: set[asyncio.Task] = set()

    @staticmethod
    def _key(session_id: str) -> str:
        return f"relay:floor:{session_id}"

    async def _load(self, session_id: str) -> Floor:
        key = self._key(session_id)
        raw, alive = await self.redis.mget(key, f"{key}:alive")
        floor = Floor.loads(raw)
        if floor.speaker and (alive.decode() if alive else None) != floor.speaker["turn_id"]:
            floor.speaker = None  # the speaker's instance stopped refreshing: free the floor
        return floor

    async def get(self, session_id: str) -> Floor:
        return await self._load(session_id)

    async def update(self, session_id: str, change: Change) -> tuple[Any, dict]:
        key = self._key(session_id)
        async with self.redis.lock(f"{key}:lock", timeout=FLOOR_LOCK_TIMEOUT_S,
                                   blocking_timeout=FLOOR_LOCK_TIMEOUT_S):
            floor = await self._load(session_id)
            before = floor.speaker
            result = change(floor)
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.set(key, floor.dumps(), ex=FLOOR_KEY_TTL_S)
                if floor.speaker is None:
                    pipe.delete(f"{key}:alive")
                elif floor.speaker != before:
                    pipe.set(f"{key}:alive", floor.speaker["turn_id"], px=SPEAKER_TTL_MS)
                await pipe.execute()
        return result, floor.public()

    def touch(self, session_id: str) -> None:
        """The speaker's audio is still arriving here: keep the floor theirs (throttled)."""
        t = time.monotonic()
        if t - self._touched.get(session_id, 0) >= SPEAKER_REFRESH_S:
            self._touched[session_id] = t
            task = asyncio.get_running_loop().create_task(
                self.redis.pexpire(f"{self._key(session_id)}:alive", SPEAKER_TTL_MS))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def drop(self, session_id: str) -> None:
        self._touched.pop(session_id, None)
        key = self._key(session_id)
        await self.redis.delete(key, f"{key}:alive")
