# Import API contract

Workspaces are per-session. Every import/index call creates a new
workspace with a unique `source_id` in a per-instance registry
(idle TTL 30 minutes, LRU cap 20; `WORKSPACE_TTL_SECONDS` /
`WORKSPACE_MAX_COUNT`). Importing never replaces another session's
workspace, nothing is auto-indexed, and imported file contents are
held in memory only, never written to disk.

## Create a workspace

All four return `200` with the same shape. This response is the only
place the creator receives the `source_id`; no other endpoint echoes
it.

```json
{
  "source_id": "9f2c...32 hex chars, unique per import (sample too)",
  "source": {"type": "github|zip|sample|local",
             "label": "owner/repo | filename.zip | sample_repo",
             "url": "https://github.com/owner/repo/tree/<ref> | null",
             "ref": "<branch/tag/sha> | null"},
  "path": "owner/repo | filename.zip | sample_repo",
  "files_scanned": 42,
  "files": [{"file": "app.py", "chunks": 3, "symbols": ["main"],
             "last_line": 120}],
  "chunks": 210,
  "skipped": {"secret": 1, "binary": 0, "vendor": 12, "hidden": 2,
              "unsupported": 5, "too_large": 0, "symlink": 0,
              "duplicate": 0, "archive": 0, "unsafe_path": 0,
              "special": 0, "total": 20},
  "skipped_total": 20,
  "elapsed_ms": 123.4,
  "workspace": { "...": "same shape as GET /api/workspace (no source_id)" }
}
```

- `POST /api/import/github` JSON `{"url": "..."}`. Only
  `https://github.com/owner/repo[.git]` and
  `https://github.com/owner/repo/tree/<ref>` (ref may contain
  slashes; it is the whole remainder, so `/tree/main/subdir` names a
  ref and will 404). Public repos only, no token is used. Without a
  ref the default branch is resolved via the GitHub API. A total
  wall-clock budget (`GITHUB_TOTAL_TIMEOUT_SECONDS`, default 25 s)
  bounds metadata + download together.
- `POST /api/import/zip` multipart form, field `file`. One common
  top-level folder is stripped, unless that folder is itself a
  secret/hidden/vendor directory (`credentials/`, `.aws/`,
  `node_modules/`, ...), so stripping can never launder skipped
  content into indexable paths. Note the hosting platform may reject
  request bodies above ~4.5 MB before the app sees them, even though
  the app cap is 10 MB.
- `POST /api/import/sample` no body. Returns a fresh unique
  `source_id` every time; `source.type` is `"sample"`. There is no
  fixed `"sample"` id anymore.
- `POST /api/index` JSON `{"path": "..."}` (local runs; public demo
  allows only `sample_repo`) returns the same shape with
  `source.type` `local` or `sample`. Local indexing obeys the same
  total caps as imports (files, total text, entries).

## Use the workspace: send `X-Source-Id`

Clients must send the `source_id` from the import response in the
**`X-Source-Id` header** (preferred transport, keeps the id out of
URLs/logs). JSON body / query `source_id` are still accepted for
backward compatibility; presenting conflicting values is a `400`
`source_id_mismatch`.

- `POST /api/ask` JSON `{"question", "top_k"?}` + header
- `GET /api/workspace` + header
- `GET /api/file?path=...` + header
- `POST /api/evaluate` + header

Semantics:

- Known, unexpired `source_id`: served from that workspace only.
  Responses include `source` but never `source_id`.
- Absent, unknown or expired `source_id`: `409` with
  `{"detail": {"code": "workspace_expired", "message": "..."}}`.
  The client should prompt to import again. Another session's
  workspace and the sample are never silently substituted, and a
  sample import (e.g. page boot) never clobbers an earlier import.
  Serverless instances do not share state, so instance churn also
  surfaces as `workspace_expired`.
- `POST /api/review` JSON `{"diff"}` is independent of any
  workspace: no source is required, a presented one is ignored, and
  the response echoes no `source`/`source_id`.
- `GET /api/health` returns only
  `{"status", "llm_provider", "auth_required", "public_demo"}`: no
  source, label, path or counts that could identify live work.

`GET /api/workspace` returns `indexed_path`, `files` (as above),
`chunks`, `public_demo`, `source`, `skipped`.
`GET /api/file` returns `file`, `lines`, `line_count`, `symbols`,
`source`, served only from the in-memory secret-filtered contents.

## Evaluator

`POST /api/evaluate` runs the 30-question golden set, which describes
the bundled sample repo, on the caller's own sample-type workspace.
On a non-sample workspace it returns `409`
`{"detail": {"code": "evaluator_sample_only", ...}}`; with an
absent/unknown/expired id it returns `409` `workspace_expired`.
Keywords are scored against the answer text only, not the cited
chunk text. Measured on the extractive fallback after that fix:
21/30 passed, answer accuracy 0.70, citation precision 1.00,
citation recall 0.90, checker pass rate 1.00 (was 27/30 / 0.90 when
chunk text counted toward keywords).

## Abuse controls

- Request bodies are capped at ~11 MB (`MAX_REQUEST_BODY_BYTES`)
  before routing/parsing, by Content-Length and by streamed bytes;
  excess is `413` `request_too_large`.
- Per-IP token buckets rate-limit imports (burst 20, 10/min), ask
  (30, 30/min), evaluate (10, 5/min) and review (20, 20/min);
  excess is `429` `rate_limited` with `Retry-After`. The client IP
  is the direct peer unless `TRUST_PROXY=1` or `PUBLIC_DEMO=1`
  (hosted behind the platform proxy), in which case the first
  `X-Forwarded-For` entry is used. Only trust the header behind a
  proxy that strips/overwrites it. `RATE_LIMIT_ENABLED=0` disables
  buckets for local tests; default is on.
- Extraction (scan/unzip/chunk) and evaluation run under bounded
  concurrency semaphores; saturation is `429` `server_busy`.
- Security headers on every response: CSP with
  `frame-ancestors 'none'`, `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`;
  API responses are `Cache-Control: no-store`. In public-demo mode
  `/docs`, `/redoc` and `/openapi.json` are `404` and HSTS is set.
  `vercel.json` pins `PUBLIC_DEMO=1`, `DATABASE_URL=:memory:` and
  `LLM_PROVIDER=gemini` for the hosted deploy.

## Errors

Import/workspace errors use `{"detail": {"code", "message",
"skipped"?}}`:

| Status | Codes |
| --- | --- |
| 400 | `source_id_mismatch` |
| 403 | `public_demo_local_index_forbidden` |
| 404 | `github_not_found` (missing or private repo/ref) |
| 403/429 | `github_rate_limited` (unauthenticated GitHub quota) |
| 409 | `workspace_expired`, `evaluator_sample_only` |
| 413 | `request_too_large`, `archive_too_large`, `uncompressed_too_large`, `too_many_entries`, `too_many_files`, `total_text_too_large`, `zip_bomb_suspected`, `index_too_large` |
| 422 | `invalid_github_url`, `invalid_zip`, `encrypted_zip`, `no_indexable_files` |
| 429 | `rate_limited`, `server_busy` |
| 502/504 | `github_unavailable`, `github_redirect_blocked`, `github_timeout` |

## Limits (env-configurable, see app/config.py)

Archive ≤ 10 MB compressed, ≤ 25 MB uncompressed, ≤ 10,000 entries
(prechecked from the ZIP End Of Central Directory record before the
central directory is parsed), ≤ 500 indexable files, ≤ 256 KB per
file, ≤ 5 MB total indexed text, compression ratio ≤ 100 for entries
over 1 MB. The same file/text/entry caps bound local indexing.
Indexed extensions:
`.py .js .jsx .ts .tsx .java .go .rb .md .txt .sql .html .css`.
Unicode format characters (Cf: zero-width, bidi controls) are
stripped from filenames and labels.

Skipped and counted: secret paths at **every** segment
(`credentials/`, `secrets/`, `.aws/`, `.ssh/`, `private/`, ... at any
depth; `.env*`, `*.pem`/`*.key` under any suffix chain such as
`cert.pem.py`; broad secret stems like `api_key.txt` /
`my-token-notes.md` in non-code files), secret **contents** (private
key blocks and known token shapes: AWS `AKIA...`, `sk-...`,
GitHub/Slack/Google tokens, credentialed URLs: drop the file;
generic `api_key = "..."` / `password: ...` assignment values are
redacted in place, line numbers preserved; each affected file counts
once under `skipped.secret`), binary/non-UTF-8, vendor/dependency/
build dirs (`node_modules`, `vendor`, `dist`, `build`, `target`,
`.git`, ...), hidden files/dirs, symlinks and special files,
duplicates, nested archives, unsafe paths (zip-slip, absolute,
drive, backslash). GitHub fetches only ever go to `api.github.com` /
`codeload.github.com` over HTTPS, 10 s per request within a 25 s
total budget, no token.
