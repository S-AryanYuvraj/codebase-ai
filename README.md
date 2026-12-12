# Codebase AI

Multi-agent codebase Q&A with **citation checking**, plus a heuristic
diff reviewer. Ask a question about an indexed repo and the answer cites
`[file:start-end]` ranges; a Checker agent verifies each citation against
the index and flags any that do not match an indexed chunk. With no API
key it answers from a labelled local extractive fallback, so the demo
runs offline once dependencies are installed.

**Live demo:** https://codebase-ai-six.vercel.app — hosted on Vercel in
public-demo mode: indexing is limited to the bundled `sample_repo`, and
with no LLM API key configured there, answers come from the labelled
local extractive fallback (`provider: mock (no API key)`), with citations
checked against the index. First request after idle can be slow
(serverless cold start).

## Architecture

```mermaid
flowchart LR
    User([User]) --> Frontend[Web frontend]
    Frontend --> API[FastAPI service]
    API --> Indexer[Indexer agent]
    API --> Retriever[Retriever agent]
    Retriever --> Answer[Answer agent]
    Answer --> Checker[Checker agent]
    API --> Reviewer[Reviewer agent]
    Indexer --> Storage[(SQLite default / PostgreSQL in Compose)]
    Retriever --> Storage
    API --> Cache[(In-memory default / Redis in Compose)]
    Answer --> Gemini[Gemini LLM, optional]
```

- The Indexer scans a repository and stores code chunks with exact line ranges.
- The Retriever finds relevant chunks for a question, and the Answer agent drafts a response with citations.
- The Checker verifies every citation in the answer against the index before the answer is returned. It checks that citations exist and cover the claimed lines; it cannot prove the prose interpretation is correct.
- The Reviewer checks unified diffs with deterministic rules for secrets, unsafe code, and missing tests. It is a heuristic first pass, not a substitute for human review, and there is no GitHub webhook integration yet.
- Gemini is the configured model provider, with a labelled local fallback when no API key is available or a provider call fails.

| Agent | File | What it does |
|---|---|---|
| Indexer | `app/agents/indexer.py` | Scans repo, chunks by function/class (window fallback), exact line ranges; never follows symlinks |
| Retriever | `app/agents/retriever.py` | TF-IDF scoring, snake/camelCase-aware tokens, symbol boost |
| Answer | `app/agents/answer.py` + `app/llm.py` | LLM answer over retrieved chunks, extractive fallback |
| Checker | `app/agents/checker.py` | Flags any citation not covered by an indexed chunk |
| Reviewer | `app/agents/reviewer.py` | Offline diff review rules with severity + line numbers |

Stack: Python 3.10+ (Docker image: 3.12), FastAPI, React 18 + Vite 5
(optional frontend), SQLite/PostgreSQL 16, in-memory cache/Redis 7,
Docker Compose, Gemini LLM. Design notes: `docs/architecture-decisions.md`.

## Run it

```bash
# Demo + core tests: no installs needed (core agents are stdlib-only)
python3 scripts/demo.py
python3 -m unittest discover -s tests   # API tests skip without FastAPI

# API + static frontend
pip install -r requirements.txt
uvicorn app.main:app --port 8000        # open http://localhost:8000
python3 -m pytest tests -q              # includes the API tests

# Docker Compose (app + PostgreSQL + Redis)
cp .env.example .env                    # set POSTGRES_PASSWORD in .env
docker compose up --build               # http://localhost:8000

# React frontend (optional, Node 18+, proxies /api to :8000)
cd frontend-react && npm install && npm run dev
```

API: `GET /` (static frontend), `GET /api/health`,
`POST /api/index {path}`, `POST /api/ask {question, top_k}`,
`POST /api/review {diff}`. Health reports the store/cache actually in
use (`sqlite`/`postgresql`/`memory`, `memory`/`redis`), so a fallback is
visible instead of silent.

Indexing is restricted to paths under `INDEX_ROOT` (default: repository
root; relative paths resolve against it). `..` traversal and symlinks
pointing outside the root are rejected or skipped, hidden directories
and `.env*` files are not indexed, and file/count limits apply
(`MAX_FILE_BYTES`, `MAX_INDEX_FILES`).

## Configuration

Environment variables only; the app does not load a `.env` file itself
(export variables locally, or let Docker Compose read `.env`). See
`.env.example` for the full list. The important ones:

| Variable | Default | Meaning |
|---|---|---|
| `LLM_PROVIDER` | `gemini` | `gemini` \| `mock` \| `openai` \| `claude` |
| `GEMINI_API_KEY` | empty | Empty = labelled local extractive fallback |
| `LLM_MODEL` | provider default | Optional model override |
| `APP_API_KEY` | empty | If set, `/api/index`, `/api/ask`, `/api/review` require an `X-API-Key` header |
| `DATABASE_URL` | local SQLite file | `sqlite:///...`, `:memory:`, or `postgresql://...` |
| `REDIS_URL` | empty (in-memory) | `redis://...` for the Redis cache |
| `INDEX_ROOT` | repository root | Only paths under here may be indexed |
| `POSTGRES_PASSWORD` | required by Compose | No default; use a long URL-safe value |
| `PUBLIC_DEMO` | empty (off) | `1` = hosted demo: sample-repo-only indexing, auto-index per instance, 20k-char review cap |

**Auth warning:** with `APP_API_KEY` unset the API is unauthenticated.
That is fine on localhost; do not expose it publicly that way, because
anyone who can reach it could index code under `INDEX_ROOT`, read
answers about it, and spend LLM quota. Set `APP_API_KEY` first (both
frontends have a field for it).

## LLM providers

Configured runtime: **Gemini** (`LLM_PROVIDER=gemini` + `GEMINI_API_KEY`).
`mock|openai|claude` are also implemented over stdlib HTTP for local
demos and provider swaps. Keys come from the environment only. A missing
key, an unknown provider, or a provider error falls back to a clearly
labelled extractive answer built from the retrieved chunks, and the
response `provider` field names what actually answered
(`gemini`, `mock`, `mock (no API key)`, `mock (LLM error)`, ...).
Provider error details are logged server-side, not returned to callers.
The fallback path is covered by tests; live provider calls need your own
key and are not exercised by the test suite.

## Tests and sample run

- Demo (`python3 scripts/demo.py`, no API key): indexes the sample repo
  (**4 files, 12 chunks**), answers two questions from the labelled
  extractive fallback with citations that pass the Checker, and reviews
  a sample diff (**4 findings**: 1 high, 1 medium, 2 low).
- Tests: **34 passed** under pytest with `requirements.txt` installed
  (includes FastAPI flow, auth, payload limits, symlink/traversal
  rejection, cache invalidation, and fallback labelling);
  **28 passed, 6 skipped** under plain `unittest` with no FastAPI
  installed (the API tests skip).

Timings printed by the demo are measured on your machine at run time;
no fixed latency numbers are claimed here.

## Design choices and limitations

- TF-IDF instead of embeddings: no ML dependencies, explainable scores,
  works offline. Trade-off: keyword overlap, not semantic search, and no
  document-length normalisation. Embeddings are the obvious next step.
- Chunking is regex-based (function/class definitions, 60-line window
  fallback), not AST-based: nested functions split their outer function,
  and class context is not carried into method chunks.
- SQLite + in-memory cache are the local defaults. Docker Compose runs
  PostgreSQL + Redis and the app uses them when `DATABASE_URL` /
  `REDIS_URL` point at them (schema in `db/schema.sql`); if they are
  unreachable it falls back and `/api/health` shows the fallback. This
  path has not been load-tested, so no performance numbers are claimed.
- One index at a time: indexing a new path replaces the previous index,
  and cached answers are invalidated on every index run.
- Indexed code is untrusted input to the LLM prompt. The prompt frames
  it as data, and the Checker validates citations, but neither is a
  complete prompt-injection defence.
- Deployment: the public demo above runs on Vercel (FastAPI preset,
  `vercel.json`, in-memory store, `PUBLIC_DEMO=1`). A single-instance
  AWS EC2 setup (Docker Compose + Nginx, HTTPS via Certbot when a domain
  is configured) is documented in `deploy/aws-ec2.md` for a persistent
  deployment; it is not currently deployed to AWS.

## Future work

- Embedding-based semantic retrieval alongside TF-IDF, with a small
  labelled question set to compare retrieval quality.
- AST-based chunking for Python, keeping class context on methods.
- GitHub webhook intake for automatic PR review.
- Persistent EC2 deployment with measured latency, if the demo outgrows serverless cold starts.
