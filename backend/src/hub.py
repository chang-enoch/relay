"""Fan-out of events to connected websockets, respecting visibility, across every instance.

Without Redis (local development, tests) messages go straight to this process's sockets.
With Redis, every message is published on the room's channel (relay:room:{sid}); each
instance subscribes and hands it to whichever of its own sockets should see it. A socket on
any instance therefore receives events committed on any other.

Presence is a sorted set per room (relay:presence:{sid}) of this-instance connections, each
scored with an expiry the instance keeps pushing forward, so an instance that dies drops out.

Messages carrying an "internal" key are instructions between instances, never sent to a
browser: they are handled once by each instance with a matching socket (see on_internal).
"""

import asyncio
import json
import logging
import time
import uuid
from collections import defaultdict
from collections.abc import Callable

log = logging.getLogger("relay.hub")

CHANNEL_PREFIX = "relay:room:"
PRESENCE_TTL_S = 30.0
PRESENCE_REFRESH_S = 10.0


class Connection:
    def __init__(self, session_id: str, participant_id: str):
        self.session_id = session_id
        self.participant_id = participant_id
        self.key = uuid.uuid4().hex[:12]
        # None is a sentinel telling the socket's sender to close (the room was deleted).
        self.queue: asyncio.Queue[dict | None] = asyncio.Queue()


class Hub:
    def __init__(self, redis=None) -> None:
        self.redis = redis
        self.instance = uuid.uuid4().hex[:8]
        self.rooms: dict[str, set[Connection]] = defaultdict(set)  # this instance's sockets
        # (session_id, message, recipient) for internal messages; set by the app.
        self.on_internal: Callable[[str, dict, str], None] = lambda sid, msg, to: None
        self._outbox: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self.redis is None:
            return
        pubsub = self.redis.pubsub()
        await pubsub.psubscribe(f"{CHANNEL_PREFIX}*")
        self._tasks = [asyncio.create_task(f) for f in
                       (self._publisher(), self._subscriber(pubsub), self._heartbeat())]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.redis is not None:
            for conns in list(self.rooms.values()):
                for conn in list(conns):
                    await self._presence_remove(conn)

    # ------------------------------------------------------------ membership
    async def add(self, conn: Connection) -> None:
        self.rooms[conn.session_id].add(conn)
        if self.redis is not None:
            await self.redis.zadd(self._presence_key(conn.session_id),
                                  {self._member(conn): time.time() + PRESENCE_TTL_S})

    async def remove(self, conn: Connection) -> None:
        conns = self.rooms.get(conn.session_id)
        if conns is not None:
            conns.discard(conn)
            if not conns:
                del self.rooms[conn.session_id]
        if self.redis is not None:
            await self._presence_remove(conn)

    async def connected_ids(self, session_id: str) -> set[str]:
        """Participants with a live socket on any instance."""
        local = {c.participant_id for c in self.rooms.get(session_id, ())}
        if self.redis is None:
            return local
        members = await self.redis.zrangebyscore(self._presence_key(session_id), time.time(), "+inf")
        return local | {m.decode().split("|", 1)[0] for m in members}

    def local_ids(self, session_id: str) -> set[str]:
        return {c.participant_id for c in self.rooms.get(session_id, ())}

    # ------------------------------------------------------------ sending
    def publish(self, events: list[dict]) -> None:
        for event in events:
            self.send(event["session_id"], event, event.get("visibility", "shared"))

    def send(self, session_id: str, message: dict, visibility: str = "shared") -> None:
        """Send to everyone ('shared') or to one participant id. Not persisted. Ordered."""
        if self.redis is None:
            self._deliver(session_id, message, visibility)
        else:
            payload = json.dumps({"m": message, "to": visibility}, separators=(",", ":"), default=str)
            self._outbox.put_nowait((f"{CHANNEL_PREFIX}{session_id}", payload))

    def close_session(self, session_id: str) -> None:
        """Ask every socket in the room, on every instance, to close."""
        self.send(session_id, {"internal": "close"})

    def _deliver(self, session_id: str, message: dict, to: str) -> None:
        internal = message.get("internal")
        if internal == "close":
            for conn in self.rooms.pop(session_id, ()):
                conn.queue.put_nowait(None)
        conns = [c for c in self.rooms.get(session_id, ()) if to == "shared" or c.participant_id == to]
        if internal:
            if to == "shared" or conns:
                self.on_internal(session_id, message, to)
            return
        for conn in conns:
            conn.queue.put_nowait(message)

    # ------------------------------------------------------------ redis plumbing
    @staticmethod
    def _presence_key(session_id: str) -> str:
        return f"relay:presence:{session_id}"

    def _member(self, conn: Connection) -> str:
        return f"{conn.participant_id}|{self.instance}|{conn.key}"

    async def _presence_remove(self, conn: Connection) -> None:
        await self.redis.zrem(self._presence_key(conn.session_id), self._member(conn))

    async def _publisher(self) -> None:
        """One task publishes everything, so this instance's messages keep their order."""
        while True:
            channel, payload = await self._outbox.get()
            for attempt in range(3):
                try:
                    await self.redis.publish(channel, payload)
                    break
                except Exception:  # noqa: BLE001
                    log.exception("publish to %s failed (attempt %d)", channel, attempt + 1)
                    await asyncio.sleep(0.2 * (attempt + 1))

    async def _subscriber(self, pubsub) -> None:
        while True:
            try:
                async for msg in pubsub.listen():
                    if msg["type"] != "pmessage":
                        continue
                    session_id = msg["channel"].decode().removeprefix(CHANNEL_PREFIX)
                    data = json.loads(msg["data"])
                    try:
                        self._deliver(session_id, data["m"], data["to"])
                    except Exception:  # noqa: BLE001
                        log.exception("delivery failed")
            except asyncio.CancelledError:
                await pubsub.aclose()
                raise
            except Exception:  # noqa: BLE001  (connection lost: resubscribe and carry on)
                log.exception("subscription lost; resubscribing")
                await asyncio.sleep(1)
                try:
                    await pubsub.psubscribe(f"{CHANNEL_PREFIX}*")
                except Exception:  # noqa: BLE001
                    log.exception("resubscribe failed")

    async def _heartbeat(self) -> None:
        """Keep this instance's presence entries fresh; drop expired ones from other instances."""
        while True:
            await asyncio.sleep(PRESENCE_REFRESH_S)
            try:
                expires = time.time() + PRESENCE_TTL_S
                async with self.redis.pipeline(transaction=False) as pipe:
                    for session_id, conns in list(self.rooms.items()):
                        key = self._presence_key(session_id)
                        pipe.zadd(key, {self._member(c): expires for c in conns})
                        pipe.zremrangebyscore(key, "-inf", time.time())
                        pipe.expire(key, int(PRESENCE_TTL_S * 4))
                    await pipe.execute()
            except Exception:  # noqa: BLE001
                log.exception("presence heartbeat failed")
