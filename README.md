# Codebase AI

I built this because LLM answers about code are hard to trust when they
do not say where they came from. You ask a question about an indexed
repo in a small workspace. A planner picks safe tools, an executor
searches and reads code, the answer cites `[file:start-end]` ranges,
and a Checker verifies each citation before you see it. Click a
citation and the exact lines open beside the answer. If a citation
fails the check, the harness retries with wider retrieval instead of
shipping it. There is also a diff reviewer and an evaluator that runs
30 golden questions and reports where the system gets it wrong. With
no API key it answers from a labelled local extractive fallback, so
the demo still runs offline once dependencies are installed.

Live demo: https://codebase-ai-six.vercel.app
It runs on Vercel in public-demo mode. The sample shop loads first so
the workspace is already working, and you can replace it with a public
GitHub repo URL, a zip upload, or the sample again. No LLM API key is
configured there, which means answers come from the labelled local
extractive fallback (`provider: mock (no API key)`) with citations
checked against the index. First request after idle can be slow.
Serverless cold start.

## Bringing a repo in

There are three inputs in the workspace:

1. Public GitHub URL, for example
   `https://github.com/owner/repo` or a branch page ending in
   `/tree/<branch>`. Private repos do not work because no GitHub token
   is used. The server only fetches from GitHub API and download hosts.
2. Zip upload, by drag and drop or file picker. The hosted demo caps
   this at 4 MB because of the platform request limit. The app cap for
   a local install is 10 MB.
3. The bundled sample shop, one click, also loaded on first open.

Imports are held in memory and never extracted to disk. Archive,
uncompressed size, entry count, file count, file size and total text
are capped. Secret files, binaries, dependency folders, hidden files,
symlinks and unsafe paths are skipped and counted in the result.
Supported text and code extensions are Python, JavaScript, TypeScript,
Java, Go, Ruby, Markdown, text, SQL, HTML and CSS.

Each import gets its own session workspace on the server, with a
30 minute idle limit. Another visitor loading the sample does not
replace your import on that instance, and calls without your session
id cannot read it. On the hosted demo a workspace can still expire
when a later request lands on a fresh instance. The API then returns a
clear workspace expired error instead of quietly answering from the
sample, and the fix is to import again. Recent imports in the browser
store only label, URL and time, never zip contents or session ids.
Secret looking files and high confidence secret values are skipped or
redacted before indexing, but that filter is not a guarantee. Do not
upload private secrets.

## How a question flows through it

```mermaid
flowchart LR
    User([User]) --> Workspace[Web workspace]
    Workspace --> API[FastAPI service]
    API --> Planner[Planner]
    Planner --> Tools[Safe tools: list, search, read, review, checks]
    Tools --> Index[(Indexed chunks)]
    Tools --> Answer[Answer step]
    Answer --> Checker[Checker]
    Checker -->|citation failed, retry| Tools
    Checker -->|verified| Workspace
    API --> Evaluator[Evaluator, 30 golden questions]
    Evaluator --> Planner
    Answer --> Model[Model API, optional]
```

The Indexer scans a repository and stores code chunks with exact line
ranges. For a question, the planner picks tools, the executor searches
and reads the best chunk, the Answer step drafts a response with
citations, and the Checker verifies every citation against the index.
A failed check retries with wider retrieval, at most twice, then falls
back to a labelled extractive answer. Every step is returned as a
trace and shown in the workspace. The Checker proves citations exist
and cover the claimed lines. It cannot prove the prose interpretation
is correct, and I do not pretend otherwise.

Tools only read the index. There is no shell tool and no arbitrary
file read. The code viewer serves indexed content only. For a local
path it also checks the file resolves inside the indexed repo and is
not a symlink. Imported GitHub and zip content is served from memory.

The Reviewer is separate. It checks unified diffs with deterministic
rules for secrets, unsafe code, and missing tests. Think of it as a
heuristic first pass, not a substitute for human review. There is no
GitHub webhook integration yet. Gemini is the configured model
provider, with a labelled local fallback when no API key is available
or a provider call fails.

| Part | File | What it does |
|---|---|---|
| Planner + executor | `app/harness.py` | Picks tools, runs the loop, retries failed citations, records the trace |
| Tools | `app/harness.py` | list_files, search_code, read_chunk, review_diff, run_checks. Index reads only |
| Indexer | `app/agents/indexer.py` | Scans a local repo or imported files, chunks by function/class (window fallback), exact line ranges; never follows symlinks |
| Importer | `app/importer.py` | Public GitHub URL and zip inputs with host, size, path and secret checks |
| Retriever | `app/agents/retriever.py` | TF-IDF scoring, snake/camelCase-aware tokens, symbol boost |
| Answer | `app/agents/answer.py` + `app/llm.py` | Model answer over retrieved chunks, extractive fallback |
| Checker | `app/agents/checker.py` | Flags any citation not covered by an indexed chunk |
| Reviewer | `app/agents/reviewer.py` | Offline diff review rules with severity + line numbers |
| Evaluator | `app/evaluator.py` + `app/golden.py` | 30 golden questions, accuracy, citation precision and recall, checker pass rate, latency, failures |

## Evaluator

`POST /api/evaluate` runs 30 golden questions about the sample shop
through the same harness. A case passes only when the expected file is
the top citation, the answer touches the expected keywords, and the
Checker passes. Most questions name the function. A few are plain
paraphrases, which is where TF-IDF is weakest.

In my last local run with the labelled fallback, 21 of 30 passed.
Citation precision was 1.00, citation recall 0.90, checker pass rate
1.00, and p50 latency was about 2 ms on this machine. Keywords are
checked in the answer text only, not in the cited code, so this is a
stricter number than an earlier run that counted both.
Run it in the demo Evaluator tab to see current numbers and the
failure list. These numbers describe this small sample repo with
fallback answers. They are not a claim about code in general or
about a live model.

Stack: Python 3.10+ (Docker image: 3.12), FastAPI, React 18 + Vite 5
(optional frontend), SQLite/PostgreSQL 16, in-memory cache/Redis 7,
Docker Compose, Gemini LLM. Design notes: `docs/architecture-decisions.md`.

## Running it locally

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

API: `GET /` (workspace), `GET /api/health`,
`POST /api/import/github {url}`, `POST /api/import/zip` with multipart
field `file`, `POST /api/import/sample`, `POST /api/index {path}` for a
local path, `POST /api/ask {question, top_k, source_id}` with plan,
trace and attempts in the response, `GET /api/workspace`,
`GET /api/file?path=...` for indexed files only,
`POST /api/evaluate`, `POST /api/review {diff}`. Import responses return
a `source_id`. Send it back on later calls so an expired imported
workspace fails clearly instead of switching repos. Full contract:
`docs/import-api.md`. Health reports the store/cache actually in
use (`sqlite`/`postgresql`/`memory`, `memory`/`redis`), so a fallback is
visible instead of silent.

Local path indexing is restricted to paths under `INDEX_ROOT`
(default: repository root; relative paths resolve against it). `..`
traversal and symlinks pointing outside the root are rejected or
skipped. GitHub and zip imports use the separate caps above. In every
input, hidden and secret files are skipped and file/count limits apply.

## Settings

Environment variables only; the app does not load a `.env` file itself
(export variables locally, or let Docker Compose read `.env`). See
`.env.example` for the full list. These are the ones that matter most:

| Variable | Default | Meaning |
|---|---|---|
| `LLM_PROVIDER` | `gemini` | `gemini` \| `mock` \| `openai` \| `claude` |
| `GEMINI_API_KEY` | empty | Empty = labelled local extractive fallback |
| `LLM_MODEL` | provider default | Optional model override |
| `APP_API_KEY` | empty | If set, import, index, ask, workspace, file, evaluate and review calls require an `X-API-Key` header |
| `DATABASE_URL` | local SQLite file | `sqlite:///...`, `:memory:`, or `postgresql://...` |
| `REDIS_URL` | empty (in-memory) | `redis://...` for the Redis cache |
| `INDEX_ROOT` | repository root | Only paths under here may be indexed |
| `POSTGRES_PASSWORD` | required by Compose | No default; use a long URL-safe value |
| `PUBLIC_DEMO` | empty (off) | `1` = hosted demo: sample loads first, GitHub and zip imports allowed with caps, local path indexing sample-only, 20k-char review cap |
| `IMPORT_MAX_ARCHIVE_BYTES` | 10485760 | Compressed GitHub or zip archive cap |
| `IMPORT_MAX_UNCOMPRESSED_BYTES` | 26214400 | Total uncompressed archive cap |
| `IMPORT_MAX_FILES` | 500 | Indexable files per import |
| `IMPORT_MAX_ENTRIES` | 10000 | Archive entries checked |
| `IMPORT_MAX_TOTAL_TEXT_BYTES` | 5242880 | Total indexed text per import |
| `GITHUB_TIMEOUT_SECONDS` | 10 | Timeout for each GitHub request |

One warning on auth: with `APP_API_KEY` unset the API is unauthenticated.
That is fine on localhost; do not expose it publicly that way, because
anyone who can reach it could import code, index code under
`INDEX_ROOT`, read answers about it, and spend LLM quota. Set `APP_API_KEY` first (both
frontends have a field for it).

## Which model answers

The configured runtime is Gemini (`LLM_PROVIDER=gemini` + `GEMINI_API_KEY`).
`mock|openai|claude` are also implemented over stdlib HTTP for local
demos and provider swaps. Keys come from the environment only. A missing
key, an unknown provider, or a provider error falls back to a clearly
labelled extractive answer built from the retrieved chunks, and the
response `provider` field names what actually answered
(`gemini`, `mock`, `mock (no API key)`, `mock (LLM error)`, ...).
Provider error details are logged server-side, not returned to callers.
The fallback path is covered by tests; live provider calls need your own
key and are not exercised by the test suite.

## What the demo and tests cover

The demo (`python3 scripts/demo.py`, no API key) indexes the sample
repo (8 files, 29 chunks), answers two questions from the labelled
extractive fallback with citations that pass the Checker, and reviews
a sample diff (4 findings: 1 high, 1 medium, 2 low).

Tests: 108 passed under pytest with `requirements.txt` installed. That
covers the planner, tool loop, citation retry with a fake model that
cites a line range that does not exist, evaluator metrics, GitHub and
zip import success and refusal paths, SSRF and redirect checks, zip
slip, symlink, bomb and secret handling, workspace expiry, the
FastAPI flow, code viewer refusal paths, auth, payload limits, cache
invalidation, and fallback labelling. Under plain `unittest` with no FastAPI installed the API
tests skip.

Timings printed by the demo are measured on your machine at run time;
no fixed latency numbers are claimed here.

## Trade-offs I know about

- I used TF-IDF instead of embeddings: no ML dependencies, explainable scores,
  works offline. Trade-off: keyword overlap, not semantic search, and no
  document-length normalisation. Embeddings are the obvious next step.
- Chunking is regex-based, not AST-based: function/class definitions, with a 60-line window
  as fallback. Nested functions split their outer function,
  and class context is not carried into method chunks.
- SQLite + in-memory cache are the local defaults. Docker Compose runs
  PostgreSQL + Redis and the app uses them when `DATABASE_URL` /
  `REDIS_URL` point at them (schema in `db/schema.sql`); if they are
  unreachable it falls back and `/api/health` shows the fallback. This
  path has not been load-tested, so no performance numbers are claimed.
- Session workspaces are in memory, capped, and expire after 30 idle
  minutes. On serverless hosting an imported workspace can expire
  between requests when the next request lands on another instance.
  The evaluator golden set only describes the sample shop, so it refuses
  to run on an imported repo instead of printing misleading numbers.
- Public GitHub imports use the unauthenticated GitHub quota. On shared
  hosting that quota can run out, and the API returns the rate limit
  error plainly. No token is stored or sent.
- Indexed code is untrusted input to the LLM prompt. The prompt frames
  it as data, and the Checker validates citations, but neither is a
  complete prompt-injection defence.
- Deployment: the public demo above runs on Vercel (FastAPI preset,
  `vercel.json`, in-memory store, `PUBLIC_DEMO=1`). A single-instance
  AWS EC2 setup (Docker Compose + Nginx, HTTPS via Certbot when a domain
  is configured) is documented in `deploy/aws-ec2.md` for a persistent
  deployment; it is not currently deployed to AWS.

## Things I would do next

- Embedding-based semantic retrieval alongside TF-IDF. The golden set
  already exists, so the comparison can be measured instead of argued.
- A model based planner behind the same plan shape, once a key is
  configured and the evaluator can judge whether it actually helps.
- AST-based chunking for Python, keeping class context on methods.
- GitHub webhook intake for automatic PR review.
- Persistent EC2 deployment with measured latency, if the demo outgrows serverless cold starts.
