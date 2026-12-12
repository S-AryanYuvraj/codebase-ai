# Architecture decisions

## Retrieval: TF-IDF before embeddings
The retriever uses TF-IDF with identifier-aware tokenization (snake_case and
camelCase split, symbol boost). It needs no ML dependencies, scores are
explainable, and it runs offline. Trade-off: it matches keywords, not
meaning. Embedding-based semantic search is future work.

## Small core, framework at the edge
Indexing, retrieval, citation checking, and diff review are standard-library
Python. FastAPI is only the HTTP layer. This keeps the core testable without
installing the web stack and keeps each component easy to reason about.

## Gemini as the configured LLM, local fallback for demos
Gemini is the preferred configured provider for cost reasons. If no API key
is configured, or a provider call fails, the service returns an extractive
answer built directly from retrieved chunks and labels the provider as a
local demo fallback. It never presents fallback output as a model answer.

## Citation checking on every answer
Every answer goes through the checker, which verifies that each
`[file:start-end]` citation exists in the index and covers the claimed
lines. This catches fabricated references. It does not prove the prose
interpretation is correct; that limitation is explicit.

## Storage
SQLite and an in-memory cache are the tested local defaults. Docker Compose
also wires PostgreSQL and Redis, with the PostgreSQL schema in
`db/schema.sql`; that path is deployment wiring and has not been
load-tested, so no performance numbers are claimed for it.

## Indexing boundary
The API only indexes paths under `INDEX_ROOT`. A caller cannot point the
indexer at arbitrary filesystem paths.

## Reviewer: deterministic rules first
PR review uses explicit rules (hardcoded secrets, eval/exec, SQL string
concatenation, bare except, debug prints, TODOs, missing tests). It is
offline, deterministic, and testable. An LLM-based review pass could be
added later, with the rules kept as a cheap first filter.

## Deployment shape
Single AWS EC2 instance with Docker Compose and Nginx is the documented
deployment target (see `deploy/aws-ec2.md`). That matches the current
scale: one app process, private database/cache ports, public traffic only
through Nginx. Horizontal scaling would require shared storage and a load
balancer; neither is part of the current setup.
