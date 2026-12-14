# Architecture decisions

## Retrieval: TF-IDF before embeddings
I kept retrieval simple on purpose. The retriever uses TF-IDF with identifier-aware tokenization (snake_case,
camelCase, and letter/digit boundaries split, symbol boost). It needs no
ML dependencies, scores are explainable, and it runs offline. Trade-off:
it matches keywords, not meaning, and scores are not length-normalised.
Embedding-based semantic search is future work.

## Small core, framework at the edge
Indexing, retrieval, citation checking, and diff review are
standard-library Python. FastAPI is only the HTTP layer, and the
PostgreSQL/Redis clients are imported lazily. This keeps the core
testable without installing the web stack and keeps each component easy
to reason about.

## Gemini as the configured LLM, local fallback for demos
Gemini is the preferred configured provider. If no API key is
configured, the provider name is unknown, or a provider call fails, the
service returns an extractive answer built directly from retrieved
chunks and labels the provider accordingly (`mock (no API key)`,
`mock (LLM error)`, ...). It never presents fallback output as a model
answer, and provider error details stay in server logs.

## Citation checking on every answer
Every answer goes through the checker, which verifies that each
`[file:start-end]` citation exists in the index, is a valid range, and
covers the claimed lines. This catches fabricated references. It does
not prove the prose interpretation is correct, and it cannot detect
uncited claims; that limitation is explicit.

## Storage and cache
SQLite and an in-memory cache are the local defaults. Docker Compose
runs PostgreSQL and Redis, and the app uses them when `DATABASE_URL` /
`REDIS_URL` point at them (schema in `db/schema.sql`). If a configured
PostgreSQL or Redis is unreachable, the app falls back to
SQLite/in-memory, logs a warning, and reports the store/cache actually
in use in `/api/health`. The Compose path has not been load-tested, so
no performance numbers are claimed for it. Cached answers are keyed by
index generation, provider, model, question, and top_k, and the cache
is cleared on every index run, so re-indexing never serves stale
answers.

## Indexing boundary
The API only indexes paths under `INDEX_ROOT`. Requested paths are
resolved with realpath, so `..` traversal cannot escape, and the
indexer never follows symlinks, hidden directories, or `.env*` files,
so a symlinked file or directory inside the root cannot leak code from
outside it. Responses use paths relative to `INDEX_ROOT`, never
absolute server paths.

## Optional API key
With `APP_API_KEY` unset the API is unauthenticated, which is only
appropriate on localhost. Setting it requires an `X-API-Key` header
(constant-time comparison) on the index, ask, workspace, file, evaluate and review endpoints; health
stays public. There is no user account system and no CORS middleware:
the frontends are same-origin or proxied.

## Reviewer: deterministic rules first
Diff review uses explicit rules (hardcoded secrets, eval/exec, SQL
string concatenation, bare except, debug prints, TODOs, missing
tests). It is offline, deterministic, and testable. It is a heuristic
first pass over a unified diff, not a GitHub integration. An LLM-based
review pass could be added later, with the rules kept as a cheap first
filter.

## How deployment is shaped
Single AWS EC2 instance with Docker Compose and Nginx is the documented
deployment target (see `deploy/aws-ec2.md`). That matches the current
scale: one app process, private database/cache ports, public traffic
only through Nginx. It is documented, not currently deployed.

## Harness before a model planner
The planner is rule based. It picks from safe tools that only read the
index, the executor runs them with step and retry caps, and every step
is returned as a trace. A failed citation check retries with wider
retrieval, then falls back to a labelled extractive answer. A model
planner can use the same plan shape later. I want the evaluator to
prove it helps before adding model cost and unpredictability.

## Evaluator with a strict pass rule
Thirty golden questions run through the same harness as the UI. A case
passes only when the expected file is the top citation, expected
keywords are touched, and the Checker passes. The strict top citation
rule matters. It caught ranking misses that a looser rule hid. The set
covers the sample shop only, so the numbers are a regression signal,
not a general claim.
