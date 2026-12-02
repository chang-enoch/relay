"""Room access: joining, the websocket's auth, and deleting a room."""

import time

import pytest
from starlette.websockets import WebSocketDisconnect

from helpers import FakeSTT, act, receive_until, snap, stream


def test_join_with_an_unknown_code_is_rejected(env):
    r = env.client.post("/sessions/join", json={"room_code": "NOPE99", "name": "Dee", "role": "Runner"})
    assert r.status_code == 404


def test_websocket_rejects_bad_tokens_with_4401(env):
    # The browser stops reconnecting on 4401, so it must arrive as a real close code.
    with stream(env.client, env.sid, "wrong") as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 4401


@pytest.mark.parametrize("first", [{"type": "ping"}, {"type": "auth"}, {"type": "auth", "token": 7}])
def test_websocket_requires_an_auth_frame_first(env, first):
    with env.client.websocket_connect(f"/sessions/{env.sid}/stream") as ws:
        ws.send_json(first)
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 4401


def test_websocket_ignores_a_token_in_the_url(env):
    # Tokens in URLs end up in access logs, so the query string is never read.
    with env.client.websocket_connect(f"/sessions/{env.sid}/stream?token={env.people['ben'][1]}") as ws:
        ws.send_json({"type": "ping"})
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 4401


def test_deleting_a_room_closes_sockets_and_revokes_access(env):
    with stream(env.client, env.sid, env.people["ben"][1]) as ws:
        ws.receive_json()  # connected (presence / turn state)
        # Only the creator may delete.
        assert env.client.delete(f"/sessions/{env.sid}", headers=env.headers("ben")).status_code == 403
        assert env.client.delete(f"/sessions/{env.sid}", headers=env.headers("ana")).status_code == 200
        types = []
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                types.append(ws.receive_json()["type"])
    assert "session.closed" in types and closed.value.code == 4401
    assert env.client.get(f"/sessions/{env.sid}/snapshot", headers=env.headers("ana")).status_code == 401
    assert act(env, "ana", type="create_request", description="x").status_code == 401


def _speaker(env):
    speaker = snap(env)["turn"]["speaker"]
    return speaker and speaker["participant_id"]


def test_a_dropped_speaker_keeps_the_floor_only_for_the_lease(env, monkeypatch):
    monkeypatch.setattr("src.pipeline.stt.LiveTranscription", FakeSTT)
    monkeypatch.setattr("src.pipeline.config.TURN_LEASE_SECONDS", 0.3)
    ben = env.people["ben"][1]
    with stream(env.client, env.sid, ben) as ws:
        ws.send_json({"type": "turn.request", "mode": "team"})
        receive_until(ws, "turn.granted")
    # Back within the lease: still Ben's turn.
    with stream(env.client, env.sid, ben) as ws:
        receive_until(ws, "turn.state")
        time.sleep(0.5)
        assert _speaker(env) == env.pid("ben")
    # Gone for longer than the lease: the floor is freed.
    deadline = time.monotonic() + 3
    while _speaker(env) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _speaker(env) is None
