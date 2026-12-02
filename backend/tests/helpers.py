"""Small helpers so tests read as the scenario they check."""

import os
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import count

import pytest
from fastapi.testclient import TestClient

from src.pipeline import App, handle_utterance

_keys = count()


@dataclass
class Env:
    client: TestClient
    relay: App
    sid: str
    room_code: str
    people: dict[str, tuple[str, str]]  # key -> (participant id, token)

    def pid(self, who: str) -> str:
        return self.people[who][0]

    def headers(self, who: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.people[who][1]}"}


def act(env: Env, who: str, **body):
    """A manual action, as the request buttons send it."""
    body.setdefault("idempotency_key", f"test-{next(_keys)}")
    return env.client.post(f"/sessions/{env.sid}/actions", json=body, headers=env.headers(who))


def create(env: Env, who: str = "ana", assignee: str | None = "ben", **details) -> dict:
    r = act(env, who, type="create_request", description="Bring 4 mics to stage left",
            assignee_id=env.pid(assignee) if assignee else None, **details)
    assert r.status_code == 200, r.text
    return r.json()["request"]


def utter(env: Env, who: str, turn: str, text: str, mode: str = "team") -> None:
    """A finished speaking turn, run through the pipeline on the app's own event loop."""
    env.client.portal.call(handle_utterance, env.relay, env.sid, env.pid(who), turn, mode, text)


def snap(env: Env, who: str = "ana") -> dict:
    return env.client.get(f"/sessions/{env.sid}/snapshot", headers=env.headers(who)).json()


def redis_or_skip() -> str:
    url = os.environ.get("RELAY_TEST_REDIS_URL")
    if not url:
        pytest.skip("set RELAY_TEST_REDIS_URL to run the Redis tests")
    return url


@contextmanager
def stream(client: TestClient, session_id: str, token: str):
    """The room websocket, authenticated the way the browser does it (first frame)."""
    with client.websocket_connect(f"/sessions/{session_id}/stream") as ws:
        ws.send_json({"type": "auth", "token": token})
        yield ws


def receive_until(ws, type_: str, limit: int = 50) -> dict:
    for _ in range(limit):
        msg = ws.receive_json()
        if msg.get("type") == type_:
            return msg
    raise AssertionError(f"no {type_} message")


class FakeSTT:
    """Stands in for Deepgram when a test takes a speaking turn."""

    def __init__(self, on_interim):
        self.error = None

    async def start(self): pass
    async def send(self, pcm): pass
    async def finish(self): return ""
    async def abort(self): pass
