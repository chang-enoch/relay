"""Shared fixtures. Every test runs against a throwaway database with stubbed AI providers.

By default: SQLite and in-process fan-out. To run the same suite the way production runs,
start Postgres and Redis (docker compose up -d postgres redis) and set
RELAY_TEST_DATABASE_URL=postgresql://relay:relay@localhost:5432/relay
RELAY_TEST_REDIS_URL=redis://localhost:6379/15
Each test then gets its own Postgres schema.
"""

import os
import tempfile
import uuid
from urllib.parse import quote

# src.main builds a default app at import time, which opens the configured database.
# Point it at a throwaway SQLite file before anything imports the package, so tests never
# touch the developer's live database (or a DATABASE_URL / REDIS_URL from the shell).
os.environ["RELAY_DB"] = os.path.join(tempfile.mkdtemp(prefix="relay-tests-"), "import.db")
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from helpers import Env  # noqa: E402
from src import llm as real_llm  # noqa: E402
from src.main import create_app  # noqa: E402


class StubLLM:
    """Replays queued results instead of calling an LLM, and records every prompt."""

    llm_input = staticmethod(real_llm.llm_input)

    def __init__(self):
        self.team: list = []  # TeamResult, or callable(payload) -> TeamResult
        self.answers: list = []  # async callable(payload, run_tool) -> Answer
        self.payloads: list[str] = []

    async def interpret_team(self, payload):
        self.payloads.append(payload)
        nxt = self.team.pop(0)
        return nxt(payload) if callable(nxt) else nxt

    async def answer_question(self, payload, run_tool):
        self.payloads.append(payload)
        return await self.answers.pop(0)(payload, run_tool)


class StubTTS:
    @staticmethod
    async def synthesize(text):
        return b"mp3"


@pytest.fixture
def database_url(tmp_path):
    """A fresh SQLite file, or a fresh schema in RELAY_TEST_DATABASE_URL's Postgres."""
    pg = os.environ.get("RELAY_TEST_DATABASE_URL")
    if not pg:
        yield str(tmp_path / "t.db")
        return
    import psycopg
    schema = f"test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    sep = "&" if "?" in pg else "?"
    yield f"{pg}{sep}options={quote(f'-c search_path={schema}')}"
    with psycopg.connect(pg, autocommit=True) as conn:
        conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture
def env(database_url):
    """A room created by Ana (Stage manager), joined by Ben (Audio tech) and Cy (Lighting)."""
    app = create_app(database_url, os.environ.get("RELAY_TEST_REDIS_URL", ""))
    with TestClient(app) as client:
        relay = app.state.relay
        relay.llm = StubLLM()
        relay.tts = StubTTS()
        r = client.post("/sessions", json={"room_name": "Gig", "setting": "Concert load-in",
                                           "name": "Ana", "role": "Stage manager"}).json()
        people = {"ana": (r["participant_id"], r["token"])}
        for key, name, role in [("ben", "Ben", "Audio tech"), ("cy", "Cy", "Lighting")]:
            j = client.post("/sessions/join", json={"room_code": r["room_code"], "name": name,
                                                    "role": role}).json()
            people[key] = (j["participant_id"], j["token"])
        yield Env(client, relay, r["session_id"], r["room_code"], people)
