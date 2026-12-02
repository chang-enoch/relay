"""Two backend instances behind a load balancer: a socket on one sees what happens on the other.

Needs Redis (RELAY_TEST_REDIS_URL); runs on SQLite or Postgres.
"""

from fastapi.testclient import TestClient

from helpers import redis_or_skip
from src.main import create_app


class FakeSTT:
    def __init__(self, on_interim):
        self.error = None

    async def start(self): pass
    async def send(self, pcm): pass
    async def finish(self): return ""
    async def abort(self): pass


def receive_until(ws, type_: str, limit: int = 50) -> dict:
    for _ in range(limit):
        msg = ws.receive_json()
        if msg.get("type") == type_:
            return msg
    raise AssertionError(f"no {type_} message")


def test_two_instances_share_events_presence_and_the_floor(database_url, monkeypatch):
    redis_url = redis_or_skip()
    monkeypatch.setattr("src.pipeline.stt.LiveTranscription", FakeSTT)
    a, b = create_app(database_url, redis_url), create_app(database_url, redis_url)

    with TestClient(a) as ca, TestClient(b) as cb:
        ana = ca.post("/sessions", json={"room_name": "Gig", "name": "Ana", "role": "Stage manager"}).json()
        ben = cb.post("/sessions/join", json={"room_code": ana["room_code"], "name": "Ben",
                                              "role": "Audio tech"}).json()
        sid = ana["session_id"]
        ana_h, ben_h = ({"Authorization": f"Bearer {p['token']}"} for p in (ana, ben))

        with ca.websocket_connect(f"/sessions/{sid}/stream?token={ana['token']}") as ws_ana, \
             cb.websocket_connect(f"/sessions/{sid}/stream?token={ben['token']}") as ws_ben:
            receive_until(ws_ana, "turn.state")
            receive_until(ws_ben, "turn.state")

            # Presence spans instances: B knows Ana is online, A knows Ben is.
            online = {p["display_name"]: p["online"]
                      for p in cb.get(f"/sessions/{sid}/snapshot", headers=ben_h).json()["participants"]}
            assert online == {"Ana": True, "Ben": True}

            # A change committed on B reaches Ana's socket on A.
            r = cb.post(f"/sessions/{sid}/actions", headers=ben_h, json={
                "type": "create_request", "description": "Two mics to stage B",
                "assignee_id": ana["participant_id"], "idempotency_key": "multi-1"})
            assert r.status_code == 200, r.text
            event = receive_until(ws_ana, "request.changed")
            assert event["payload"]["request"]["details"]["description"] == "Two mics to stage B"

            # One floor for the room: Ana takes it on A, so Ben (on B) has to wait in line.
            ws_ana.send_json({"type": "turn.request", "mode": "team"})
            receive_until(ws_ana, "turn.granted")
            ws_ben.send_json({"type": "turn.request", "mode": "team"})
            state = receive_until(ws_ben, "turn.state")
            while state["payload"]["queue"] != [ben["participant_id"]]:
                state = receive_until(ws_ben, "turn.state")
            assert state["payload"]["speaker"]["participant_id"] == ana["participant_id"]
            turn = cb.get(f"/sessions/{sid}/snapshot", headers=ben_h).json()["turn"]
            assert turn["speaker"]["participant_id"] == ana["participant_id"]

            # Ana releases on A; the floor passes to Ben, whose instance (B) starts his turn.
            ws_ana.send_json({"type": "turn.release", "mode": "team"})
            granted = receive_until(ws_ben, "turn.granted")
            assert granted["payload"]["mode"] == "team"
            turn = ca.get(f"/sessions/{sid}/snapshot", headers=ana_h).json()["turn"]
            assert turn["speaker"]["participant_id"] == ben["participant_id"]
