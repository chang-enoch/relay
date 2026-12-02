# Relay

[![CI](https://github.com/chang-enoch/relay/actions/workflows/ci.yml/badge.svg)](https://github.com/chang-enoch/relay/actions/workflows/ci.yml)

A voice-first team chatroom. Relay turns each utterance into a concise
summary in one shared feed, tracks the requests in it, and keeps messages with outstanding
requests highlighted until they're completed or cancelled. **Ask Relay** answers read-only
questions about the room privately, with an option to share the answer.

```
backend/   Python · FastAPI · SQLite or Postgres · Redis (uv)
frontend/  Next.js static export · TypeScript · Tailwind (npm)
infra/     Terraform · AWS: CloudFront, S3, ALB, ECS Fargate, RDS, ElastiCache
```

## Run it

Needs Python 3.13+ with [uv](https://docs.astral.sh/uv/), and Node 20+.

```bash
# 1. Keys
cp backend/.env.example backend/.env    # fill in the keys

# 2. Backend  → http://localhost:8000
cd backend && uv run uvicorn src.main:app --reload

# 3. Frontend → http://localhost:3000
cd frontend && npm install && npm run dev
```

Open the app at **http://localhost:3000** (not 127.0.0.1: the backend's CORS setting allows
`localhost` only). The backend logs any missing provider keys at startup, and the room's status pills
show which providers are configured.

### Production shape, locally (Docker)

```bash
docker compose up --build    # → http://localhost:8080
```

Postgres, Redis, **two backend replicas** and the static frontend behind nginx, which serves the
pages and spreads API and websocket traffic round-robin over the replicas — the same layout as
CloudFront → ALB → ECS tasks in AWS. Keys still come from `backend/.env`.

## Deploy to AWS

```
browser ──HTTPS──▶ CloudFront ─┬─ /*          ─▶ S3 (static frontend)
                               └─ /sessions*  ─▶ ALB ─▶ ECS Fargate (2 tasks)
                                                           │            │
                                                  RDS Postgres   ElastiCache (Valkey)
```

The whole stack is Terraform, deployed from GitHub Actions through OIDC (no stored AWS keys).
**Actions → Deploy** brings it up from nothing in about 15 minutes, and **Actions → Destroy**
tears it down. Pushes and pull requests run CI: backend tests on SQLite and on Postgres + Redis
(including two instances sharing a room), the frontend build, and Terraform validation.
[`infra/README.md`](infra/README.md) covers the design decisions and how to run it by hand.

## Try it

Open two browser windows, create a room in one and join with the code in
the other. Enable the microphone, then hold **Hold to talk** (or Space):

- "Alex, bring two wireless mics to stage B by six thirty" → a highlighted message with a request.
- As Alex: "On it, five minutes" → accepted, still highlighted. "Done" → highlight clears.
- As the requester: "Actually make that four" → the request returns to Open and Alex is asked to confirm.
- **Ask Relay** → "What's still outstanding?" → private answer with sources; **Share to room** posts a labelled copy.

## How it works

- **Turns.** The server grants one team speaker at a time (others queue). Only the granted speaker's
  LiveKit mic is unmuted, and only their PCM audio (sent over the app websocket) is transcribed by
  Deepgram. A disconnected speaker loses the turn after a 5 s lease.
- **Pipeline** (`pipeline.py`): finalized utterance → dedupe by (participant, turn) → the LLM with
  `name`, `role`, `content`, `mode`, `source_utterance_id` and a compact `current_state` → every
  proposal through the request engine → one atomic commit → broadcast.
  Failures change nothing and tell the speaker privately.
- **Models** (`llm_providers.py`): Gemini, OpenAI (or any OpenAI-compatible API through
  `OPENAI_BASE_URL`) or Anthropic, chosen with `LLM_PROVIDER` in `backend/.env`. All three share the
  same prompts and tool schemas; each adapter only translates function calling.
- **Request engine** (`requests_engine.py`): the single path for AI proposals and manual actions —
  identity, permissions, lifecycle transitions, `expected_version`, idempotency keys. Material
  changes (description, quantity, destination, instructions, assignee) bump `instruction_revision`,
  clear acceptance and send active work back to Open.
- **Running several instances.** With `REDIS_URL` set, any number of backend instances can serve
  one room (`hub.py`, `turns.py`). Every event is published on the room's Redis channel and each
  instance forwards it to its own sockets. Presence is a sorted set of connections whose expiry each
  instance keeps pushing forward. The speaking floor is one JSON value per room, changed under a
  Redis lock. A grant is routed to the instance holding the speaker's socket, which runs their
  transcription. A speaker whose instance dies loses the floor after 30 s. Postgres row locks keep
  event sequences gap-free across instances. Without Redis, everything stays in one process.
- **Questions** use only read-only tools (`get_status`, `get_request`, `search_messages`,
  `get_updates_since`), and the answer is spoken to the asker through ElevenLabs. Private exchanges
  never enter shared state, prompts, snapshots or replay.

Deliberate simplifications for a demo:
- Mic audio reaches the backend over the app websocket rather than a server-side LiveKit worker, and
  spoken answers are played by the asker's browser rather than published as a LiveKit track.
- Database calls are synchronous (one connection per instance) and briefly block the event loop.
  That's fine at this scale; a busier deployment would use an async driver and a connection pool.
- The join rate limit (20 per minute per client address) is counted per instance.
- Data older than 7 days is purged hourly by every instance (the delete is idempotent).

## Tests

```bash
cd backend
uv run ruff check . && uv run pytest              # SQLite, single process
docker compose up -d postgres redis               # then the same suite on Postgres + Redis,
RELAY_TEST_DATABASE_URL=postgresql://relay:relay@localhost:5432/relay \
RELAY_TEST_REDIS_URL=redis://localhost:6379/15 uv run pytest
```

Covers lifecycle transitions, permissions, version conflicts (including a write that loses a race
to another instance), idempotency, duplicate utterances, invalid proposals, AI failure,
clarifications, read-only questions, private-exchange isolation, speaking turns and their lease,
room access, and two instances sharing a room through Redis (with a stubbed LLM).
