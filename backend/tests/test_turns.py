"""Speaking turns: one team speaker at a time and a FIFO queue, in memory or in Redis."""

import asyncio

import pytest

from src.turns import Floor, MemoryFloors, RedisFloors
from helpers import redis_or_skip


def test_first_request_gets_the_floor_and_others_queue():
    floor = Floor()
    floor.request("ana")
    ana = floor.grant_next()
    assert ana is not None and floor.speaker == ana and ana["participant_id"] == "ana"
    floor.request("ben")
    floor.request("cy")
    assert floor.grant_next() is None
    assert floor.public()["queue"] == ["ben", "cy"]
    # Asking again while holding the floor or already queued changes nothing.
    floor.request("ana")
    floor.request("ben")
    assert floor.queue == ["ben", "cy"]


def test_release_hands_the_floor_to_the_next_in_line():
    floor = Floor()
    floor.request("ana")
    floor.grant_next()
    floor.request("ben")
    ended = floor.release("ana")
    assert ended is not None and floor.speaker is None
    nxt = floor.grant_next()
    assert nxt is not None and nxt["participant_id"] == "ben" and floor.queue == []
    assert floor.grant_next() is None  # someone already holds it


def test_cancel_leaves_the_queue():
    floor = Floor()
    floor.request("ana")
    floor.grant_next()
    floor.request("ben")
    floor.cancel("ben")
    floor.release("ana")
    assert floor.grant_next() is None and floor.speaker is None


def test_only_the_speaker_can_release_the_floor():
    floor = Floor()
    floor.request("ana")
    floor.grant_next()
    assert floor.release("ben") is None
    assert floor.is_speaker("ana")


def test_floor_round_trips_through_json():
    floor = Floor()
    floor.request("ana")
    floor.grant_next()
    floor.request("ben")
    copy = Floor.loads(floor.dumps())
    assert copy == floor and Floor.loads(None) == Floor()


def _grant(pid):
    def change(floor):
        floor.request(pid)
        return floor.grant_next()
    return change


def test_memory_floors_keep_one_floor_per_room():
    async def run():
        floors = MemoryFloors()
        granted, public = await floors.update("room1", _grant("ana"))
        assert granted["participant_id"] == "ana" and public["speaker"] == granted
        assert (await floors.get("room2")).speaker is None
        await floors.drop("room1")
        assert (await floors.get("room1")).speaker is None
    asyncio.run(run())


def test_redis_floors_are_shared_and_serialised():
    """Two instances (two clients) race for one room's floor: exactly one wins."""
    url = redis_or_skip()

    async def run():
        from redis.asyncio import Redis
        a, b = Redis.from_url(url), Redis.from_url(url)
        sid = "ses_test_floor"
        fa, fb = RedisFloors(a), RedisFloors(b)
        await fa.drop(sid)
        results = await asyncio.gather(*[(fa if i % 2 else fb).update(sid, _grant(f"p{i}"))
                                         for i in range(10)])
        grants = [g for g, _ in results if g]
        assert len(grants) == 1
        floor = await fb.get(sid)
        assert floor.speaker == grants[0] and len(floor.queue) == 9
        await fa.drop(sid)
        await a.aclose()
        await b.aclose()
    asyncio.run(run())


def test_redis_floor_frees_itself_when_the_speakers_instance_stops_refreshing():
    url = redis_or_skip()

    async def run():
        from redis.asyncio import Redis
        r = Redis.from_url(url)
        sid = "ses_test_alive"
        floors = RedisFloors(r)
        await floors.drop(sid)
        await floors.update(sid, _grant("ana"))
        assert (await floors.get(sid)).is_speaker("ana")
        await r.delete(f"relay:floor:{sid}:alive")  # as if the TTL ran out
        assert (await floors.get(sid)).speaker is None
        await floors.drop(sid)
        await r.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("raw", [b'{"speaker":null,"queue":["x"]}', '{"queue":[]}'])
def test_floor_loads_tolerates_bytes_and_missing_fields(raw):
    assert isinstance(Floor.loads(raw), Floor)
