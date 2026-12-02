"""FastAPI app: REST routes and the per-participant websocket."""

import asyncio
import hashlib
import json
import logging
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from livekit import api
from pydantic import BaseModel, Field
from redis.asyncio import Redis

from . import config
from .db import Database, dumps, new_id, now, purge_expired, row_dict
from .hub import Connection, Hub
from .pipeline import App, ephemeral, handle_utterance, share_answer
from .requests_engine import ALL_PERMISSIONS, ActionError, Actor, Context, execute, public_participant, public_request
from .state import serialize_message
from .turns import MemoryFloors, RedisFloors

log = logging.getLogger("relay")
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
AUDIO_TAGS = {1: "team", 2: "ask"}
WS_AUTH_TIMEOUT_S = 10
PURGE_INTERVAL_S = 3600


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class CreateBody(BaseModel):
    room_name: str = Field(min_length=1, max_length=80)
    setting: str = Field(default="", max_length=500)
    name: str = Field(min_length=1, max_length=60)
    role: str = Field(min_length=1, max_length=60)


class JoinBody(BaseModel):
    room_code: str = Field(min_length=4, max_length=12)
    name: str = Field(min_length=1, max_length=60)
    role: str = Field(min_length=1, max_length=60)


class RateLimiter:
    """Sliding-window limit per key, in this process (so N instances allow up to N × limit)."""

    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self.hits: dict[str, deque] = defaultdict(deque)
        self._swept = time.monotonic()

    def allow(self, key: str) -> bool:
        t = time.monotonic()
        if t - self._swept > self.window:  # forget idle keys, so memory stays bounded
            self.hits = defaultdict(deque, {k: q for k, q in self.hits.items() if q[-1] > t - self.window})
            self._swept = t
        q = self.hits[key]
        while q and q[0] <= t - self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(t)
        return True


def client_key(request: Request) -> str:
    """The caller's address. Each trusted proxy appends the address it saw to X-Forwarded-For,
    so behind N of them the Nth entry from the right is the client. Entries further left came
    from the client itself and can't be trusted."""
    hops = config.TRUSTED_PROXY_HOPS
    if hops:
        chain = [a.strip() for a in request.headers.get("x-forwarded-for", "").split(",") if a.strip()]
        if len(chain) >= hops:
            return chain[-hops]
    return request.client.host if request.client else "?"


def create_app(database_url: str | None = None, redis_url: str | None = None) -> FastAPI:
    """database_url: a SQLite path or postgresql:// URL. redis_url: set when several instances
    serve the same rooms (fan-out, presence and the speaking floor then live in Redis)."""
    redis_url = config.REDIS_URL if redis_url is None else redis_url
    redis = Redis.from_url(redis_url) if redis_url else None
    hub = Hub(redis)
    db = Database(database_url or config.DATABASE_URL, publish=hub.publish)
    relay = App(db, hub, RedisFloors(redis) if redis else MemoryFloors())
    joins = RateLimiter(limit=20, window=60)

    async def purge_periodically():
        """Enforce retention while running, not just at startup (tasks can run for weeks).
        Running it on every instance is harmless: the delete is idempotent."""
        while True:
            try:
                purged = purge_expired(db, config.RETENTION_DAYS)
                if purged:
                    log.info("purged %d expired sessions", purged)
            except Exception:
                log.exception("retention purge failed")
            await asyncio.sleep(PURGE_INTERVAL_S)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if not logging.getLogger().handlers:  # uvicorn only configures its own loggers
            logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s: %(message)s")
        missing = config.missing_keys()
        if missing:
            log.warning("Missing provider keys (set them in backend/.env): %s", ", ".join(missing))
        log.info("database: %s; fan-out: %s", "postgres" if db.postgres else "sqlite",
                 f"redis (instance {hub.instance})" if redis else "in-process")
        await hub.start()
        purger = asyncio.create_task(purge_periodically())
        try:
            yield
        finally:
            purger.cancel()
            await asyncio.gather(purger, return_exceptions=True)
            await hub.stop()
            if redis:
                await redis.aclose()

    app = FastAPI(title="Relay", lifespan=lifespan)
    app.state.relay = relay
    app.add_middleware(CORSMiddleware, allow_origins=config.CORS_ORIGINS, allow_methods=["*"],
                       allow_headers=["*"])

    @app.exception_handler(ActionError)
    async def action_error(_: Request, e: ActionError):
        status = {"forbidden": 403, "not_found": 404, "version_conflict": 409}.get(e.code, 400)
        return JSONResponse({"code": e.code, "message": e.message}, status_code=status)

    async def auth(session_id: str, authorization: str = Header(default="")) -> Actor:
        token = authorization.removeprefix("Bearer ").strip()
        row = db.one("SELECT * FROM participants WHERE authenticated_subject = ? AND session_id = ?",
                     (hash_token(token), session_id)) if token else None
        if row is None:
            raise HTTPException(401, "Invalid or expired credentials for this room.")
        return Actor.from_row(row)

    def add_participant(tx, session_id: str, name: str, role: str, perms: list[str]) -> tuple[dict, str]:
        token = secrets.token_urlsafe(32)
        pid = new_id("par")
        tx.execute("INSERT INTO participants (id, session_id, display_name, role, permissions,"
                   " authenticated_subject, created_at) VALUES (?,?,?,?,?,?,?)",
                   (pid, session_id, name.strip(), role.strip(), dumps(perms), hash_token(token), now()))
        participant = public_participant(tx.one("SELECT * FROM participants WHERE id = ?", (pid,)))
        tx.emit(session_id, "participant.joined", {"participant": participant})
        return participant, token

    @app.get("/health")
    async def health():
        return {"ok": True, "providers": config.provider_status(), "llm_provider": config.LLM_PROVIDER,
                "model": config.LLM_MODEL}

    @app.post("/sessions")
    async def create_session(body: CreateBody, request: Request):
        if not joins.allow(client_key(request)):
            raise HTTPException(429, "Too many attempts. Wait a minute and try again.")
        with db.tx() as tx:
            for _ in range(20):
                code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
                if not tx.one("SELECT 1 FROM sessions WHERE room_code = ?", (code,)):
                    break
            else:
                raise HTTPException(503, "Could not allocate a room code.")
            sid = new_id("ses")
            tx.execute("INSERT INTO sessions (id, room_code, name, setting, created_at) VALUES (?,?,?,?,?)",
                       (sid, code, body.room_name.strip(), body.setting.strip(), now()))
            participant, token = add_participant(tx, sid, body.name, body.role, list(ALL_PERMISSIONS))
            tx.execute("UPDATE sessions SET created_by = ? WHERE id = ?", (participant["id"], sid))
        return {"session_id": sid, "room_code": code, "participant_id": participant["id"], "token": token}

    @app.post("/sessions/join")
    async def join_session(body: JoinBody, request: Request):
        if not joins.allow(client_key(request)):
            raise HTTPException(429, "Too many join attempts. Wait a minute and try again.")
        code = body.room_code.strip().upper()
        session = db.one("SELECT * FROM sessions WHERE room_code = ?", (code,))
        if session is None:
            raise HTTPException(404, "That room code is invalid or the room has closed.")
        with db.tx() as tx:
            participant, token = add_participant(tx, session["id"], body.name, body.role, [])
        return {"session_id": session["id"], "room_code": code, "participant_id": participant["id"],
                "token": token}

    @app.post("/sessions/{session_id}/audio-token")
    async def audio_token(session_id: str, actor: Actor = Depends(auth)):
        if not config.provider_status()["audio"]:
            raise HTTPException(503, "LiveKit is not configured on the server.")
        token = (api.AccessToken(config.LIVEKIT_API_KEY, config.LIVEKIT_API_SECRET)
                 .with_identity(actor.id).with_name(actor.name)
                 .with_grants(api.VideoGrants(room_join=True, room=session_id, can_publish=True,
                                              can_subscribe=True, can_publish_data=False,
                                              can_publish_sources=["microphone"]))
                 .to_jwt())
        return {"url": config.LIVEKIT_URL, "token": token}

    @app.get("/sessions/{session_id}/snapshot")
    async def snapshot(session_id: str, actor: Actor = Depends(auth)):
        session = db.one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        online = await hub.connected_ids(session_id)
        participants = [
            {**public_participant(r), "online": r["id"] in online}
            for r in db.all("SELECT * FROM participants WHERE session_id = ? ORDER BY created_at", (session_id,))
        ]
        return {
            "session": {k: session[k] for k in ("id", "room_code", "name", "setting", "created_by", "created_at")},
            "me": actor.id,
            "participants": participants,
            "messages": [serialize_message(db, r) for r in db.all(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY timestamp", (session_id,))],
            "requests": [public_request(r) for r in db.all(
                "SELECT * FROM requests WHERE session_id = ? ORDER BY created_at", (session_id,))],
            "request_events": [row_dict(r, ("before", "after")) for r in db.all(
                "SELECT * FROM request_events WHERE session_id = ? ORDER BY sequence", (session_id,))],
            "exchanges": [row_dict(r, ("source_message_ids",)) for r in db.all(
                "SELECT * FROM bot_exchanges WHERE session_id = ? AND asker_id = ? ORDER BY created_at",
                (session_id, actor.id))],
            "clarifications": [dict(r) for r in db.all(
                "SELECT * FROM clarifications WHERE session_id = ? AND resolved_at IS NULL AND expires_at > ?",
                (session_id, now()))],
            "turn": await relay.room(session_id).floor_state(),
            "providers": config.provider_status(),
            "latest_sequence": session["event_seq"],
        }

    @app.get("/sessions/{session_id}/events")
    async def events(session_id: str, after: int = 0, actor: Actor = Depends(auth)):
        rows = db.all("SELECT * FROM events WHERE session_id = ? AND sequence > ?"
                      " AND visibility IN ('shared', ?) ORDER BY sequence LIMIT 1000",
                      (session_id, after, actor.id))
        return {"events": [row_dict(r, ("payload",)) for r in rows]}

    # Manual actions don't take the room lock. Concurrent writers (a voice turn, or an action on
    # another instance) are kept apart by each request's version: whoever commits second gets a
    # version conflict, and a voice turn retries once.
    @app.post("/sessions/{session_id}/actions")
    async def actions(session_id: str, body: dict, actor: Actor = Depends(auth)):
        with db.tx() as tx:
            return execute(tx, actor, body, Context(origin="manual"))

    @app.post("/sessions/{session_id}/answers/{exchange_id}/share")
    async def share(session_id: str, exchange_id: str, actor: Actor = Depends(auth)):
        return {"message": share_answer(relay, session_id, actor.id, exchange_id)}

    @app.delete("/sessions/{session_id}")
    async def delete_session(session_id: str, actor: Actor = Depends(auth)):
        if not actor.can("delete_session"):
            raise HTTPException(403, "You don't have permission to delete this room.")
        room = relay.rooms.pop(session_id, None)
        if room:
            async with room.lock:  # let a commit in progress finish, then stop everything else
                await room.close()
        db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        await relay.floors.drop(session_id)
        hub.send(session_id, ephemeral("session.closed", {}))
        hub.close_session(session_id)
        return {"ok": True}

    async def authenticate(ws: WebSocket, session_id: str) -> Actor | None:
        """The first frame must be {"type": "auth", "token": ...}. The token travels in a frame
        rather than the URL, where server and proxy logs would record it."""
        try:
            first = await asyncio.wait_for(ws.receive_json(), WS_AUTH_TIMEOUT_S)
        except WebSocketDisconnect:
            return None
        except (TimeoutError, ValueError, KeyError):  # too slow, not JSON, or a binary frame
            first = None
        token = first.get("token") if isinstance(first, dict) and first.get("type") == "auth" else None
        if isinstance(token, str):
            try:
                return await auth(session_id, f"Bearer {token}")
            except HTTPException:
                pass
        await ws.close(code=4401)  # the client stops reconnecting on this code
        return None

    @app.websocket("/sessions/{session_id}/stream")
    async def stream(ws: WebSocket, session_id: str):
        await ws.accept()  # accept first: a close before accept never reaches the browser's code
        actor = await authenticate(ws, session_id)
        if actor is None:
            return
        room = relay.room(session_id)
        conn = Connection(session_id, actor.id)
        await hub.add(conn)
        room.connected(actor.id)
        hub.send(session_id, ephemeral("presence", {"participant_id": actor.id, "online": True}))
        conn.queue.put_nowait(ephemeral("turn.state", await room.floor_state()))

        async def sender():
            while (msg := await conn.queue.get()) is not None:
                await ws.send_json(msg)
            await ws.close(code=4401)  # room deleted

        send_task = asyncio.create_task(sender())
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes"):
                    data = msg["bytes"]
                    mode = AUDIO_TAGS.get(data[0])
                    if mode:
                        await room.audio(actor.id, mode, data[1:])
                    continue
                try:
                    control = json.loads(msg.get("text") or "{}")
                except json.JSONDecodeError:
                    continue
                kind = control.get("type")
                if kind == "turn.request":
                    await room.request_turn(actor.id, "ask" if control.get("mode") == "ask" else "team")
                elif kind == "turn.release":
                    await room.release_turn(actor.id, control.get("mode"))
                elif kind == "turn.cancel":
                    await room.cancel_turn(actor.id)
                elif kind == "utterance.text":
                    # Typed fallback: same pipeline, same identity, its own turn id.
                    text = str(control.get("text") or "")[:2000]
                    mode = "ask" if control.get("mode") == "ask" else "team"
                    room.spawn(handle_utterance(relay, session_id, actor.id, new_id("typed"), mode, text))
                elif kind == "ping":
                    conn.queue.put_nowait(ephemeral("pong", {}))
        except WebSocketDisconnect:
            pass
        finally:
            send_task.cancel()
            # Shielded: if this handler is itself being cancelled (shutdown, client teardown),
            # the cleanup still runs to the end instead of stopping at its first await.
            await asyncio.shield(left(room, conn, actor))
            await asyncio.gather(send_task, return_exceptions=True)

    async def left(room, conn: Connection, actor: Actor) -> None:
        """A socket closed: update presence, and start the turn lease if that was their last one."""
        session_id = conn.session_id
        await hub.remove(conn)
        if actor.id not in await hub.connected_ids(session_id):
            db.execute(
                "UPDATE participants SET last_seen_sequence ="
                " (SELECT event_seq FROM sessions WHERE id = ?) WHERE id = ?", (session_id, actor.id))
            hub.send(session_id, ephemeral("presence", {"participant_id": actor.id, "online": False}))
            room.disconnected(actor.id)

    return app


app = create_app()
