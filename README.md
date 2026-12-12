# Codebase AI

Multi-agent codebase Q&A with **verified citations**, plus a heuristic PR
reviewer. Ask a question about a repo; every claim comes back with a
`[file:start-end]` citation, and a Checker agent verifies each citation
against the index before you trust it. Runs fully offline with no API key.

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
    Indexer --> Storage[(PostgreSQL or SQLite)]
    Retriever --> Storage
    API --> Cache[(Redis cache)]
    Answer --> Gemini[Gemini LLM]
```

- The Indexer scans a repository and stores code chunks with exact line ranges.
- The Retriever finds relevant chunks for a question, and the Answer agent drafts a response with citations.
- The Checker verifies every citation against the index before the answer is returned.
- The Reviewer checks pull-request diffs with deterministic rules for secrets, unsafe code, and missing tests.
- Gemini is the configured model provider, with a labelled local fallback when no API key is available.


| Agent | File | What it does |
|---|---|---|
| Indexer | `app/agents/indexer.py` | Scans repo, chunks by function/class (window fallback), exact line ranges |
| Retriever | `app/agents/retriever.py` | TF-IDF scoring, snake/camelCase-aware tokens, symbol boost |
| Answer | `app/agents/answer.py` + `app/llm.py` | LLM answer over retrieved chunks, extractive mock fallback |
| Checker | `app/agents/checker.py` | Flags any citation not covered by an indexed chunk |
| Reviewer | `app/agents/reviewer.py` | Offline diff review rules with severity + line numbers |

## Run it

```bash
# Demo + tests: zero installs needed (core is stdlib-only)
python3 scripts/demo.py
python3 -m unittest discover -s tests        # API test skips without FastAPI

# API + frontend
pip install -r requirements.txt
uvicorn app.main:app --port 8000             # open http://localhost:8000
python3 -m pytest tests -q                   # includes API test

# Docker (app + PostgreSQL + Redis)
docker compose up --build                    # http://localhost:8000

# React frontend (optional, proxies /api to :8000)
cd frontend-react && npm install && npm run dev
```

API: `GET /api/health`, `POST /api/index {path}`,
`POST /api/ask {question, top_k}`, `POST /api/review {diff}`.
Indexing is restricted to paths under `INDEX_ROOT` (default: cwd).

## LLM providers

Configured runtime: **Gemini** (`LLM_PROVIDER=gemini` + `GEMINI_API_KEY`),
chosen for its free tier / low cost for a small deployment.
`mock|openai|claude` remain supported for local demos and provider swaps.
Keys come from env only, optional `LLM_MODEL`. Missing key or provider
error falls back to a clearly labelled local demo fallback (extractive
answer from retrieved chunks) and the response names the provider
that actually answered. See `.env.example`. Never commit real keys.

## Tests and sample run

Sample-repository run with the local demo fallback:

- Demo: indexed **4 files → 12 chunks in 0.55 ms**; two questions answered
  with verified citations in **1.15 ms / 0.56 ms** (extractive fallback, no
  network); sample diff review: **4 findings** (1 high, 1 medium, 2 low).
- Tests: **18 passed** under pytest (incl. FastAPI flow) in 0.58 s;
  **17 passed, 1 skipped** under plain `unittest` with no FastAPI installed.

Reproduce: `python3 scripts/demo.py` and the test commands above.

## Design choices and limitations

- TF-IDF instead of embeddings: no ML deps, explainable scores, works
  offline. Trade-off: keyword overlap, not semantic search. Embeddings are
  the obvious next step (see Future work).
- SQLite + in-memory cache are the tested local defaults. `docker-compose.yml`
  runs PostgreSQL + Redis and `db/schema.sql` mirrors the tables; the
  Postgres path is deployment wiring, not yet load-tested — no numbers are
  claimed for it.
- Checker verifies citations exist and cover the claimed lines; it does not
  prove the prose interpretation is correct. It does not validate the interpretation itself.
- Deployment: AWS EC2 deployment is documented in `deploy/aws-ec2.md`
  (single instance, Docker Compose, Nginx, and HTTPS through Certbot
  when a domain is configured). It is not currently deployed to a
  public AWS demo.


## Future work

- Embedding-based semantic retrieval alongside TF-IDF, with a small
  labelled question set to compare retrieval quality.
- PostgreSQL-backed index storage exercised end to end, not only DDL.
- GitHub webhook intake for automatic PR review.
- Live EC2 deployment with a public demo URL and measured latency.

