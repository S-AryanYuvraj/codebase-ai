"""Regression tests for the pre-deploy security fixes: per-session
workspace isolation, secret path/content filtering, rate limiting,
body caps, security headers/docs lockout, and importer hardening.
"""
import io
import os
import struct
import sys
import tempfile
import time
import unittest
import warnings
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.agents.indexer import Indexer, filter_secret_content, skip_reason
from app.config import Config
from app.evaluator import evaluate
from app.importer import (ImportFailure, ImportLimits, WorkspaceExpired,
                          extract_zip, fetch_github_archive,
                          sanitize_zip_label)
from app.models import Chunk
from app.service import CodebaseService
from app.store import InMemoryStore, MemoryCache

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def make_zip(entries):
    buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data in entries:
                zf.writestr(name, data)
    return buf.getvalue()


def limits(**overrides):
    base = dict(max_archive_bytes=10 * 1024 * 1024,
                max_uncompressed_bytes=25 * 1024 * 1024,
                max_files=500, max_entries=10000,
                max_total_text_bytes=5 * 1024 * 1024,
                max_file_bytes=262144, github_timeout_seconds=10)
    base.update(overrides)
    return ImportLimits(**base)


def make_service(**config_kw):
    return CodebaseService(
        config=Config(llm_provider="mock", index_root=ROOT, **config_kw),
        store=InMemoryStore(), cache=MemoryCache())


def repo(marker):
    return make_zip([
        ("app.py", f"def {marker}_charge(amount):\n"
                   f"    return amount  # {marker}\n"),
        ("README.md", f"# {marker}\n")])


class TestWorkspaceIsolation(unittest.TestCase):
    def test_two_imports_coexist_and_caches_do_not_cross(self):
        svc = make_service()
        a = svc.import_zip(repo("alpha"), "a.zip")
        b = svc.import_zip(repo("beta"), "b.zip")
        self.assertNotEqual(a["source_id"], b["source_id"])
        for result, marker in ((a, "alpha"), (b, "beta")):
            sid = result["source_id"]
            code = svc.read_file("app.py", source_id=sid)
            self.assertIn(marker, "\n".join(code["lines"]))
            self.assertNotIn("source_id", code)
            answer = svc.ask(f"how does {marker}_charge work",
                             source_id=sid)
            self.assertIn(marker, answer["text"])
            self.assertNotIn("source_id", answer)
            # Second ask is cached, still only for this workspace.
            again = svc.ask(f"how does {marker}_charge work",
                            source_id=sid)
            self.assertTrue(again["cached"])
            self.assertIn(marker, again["text"])
        # Health/review identify neither workspace.
        self.assertNotIn(a["source_id"], str(svc.stats()))
        self.assertNotIn("a.zip", str(svc.stats()))
        review = svc.review("+eval(x)\n", source_id=a["source_id"])
        self.assertNotIn("source", review)
        self.assertNotIn(a["source_id"], str(review))

    def test_no_source_cannot_read_anything(self):
        svc = make_service(public_demo=True)
        svc.import_zip(repo("alpha"), "a.zip")
        svc.import_sample()
        for call in (lambda: svc.ask("q"),
                     lambda: svc.workspace(),
                     lambda: svc.read_file("app.py"),
                     lambda: svc.evaluate(),
                     lambda: svc.ask("q", source_id="sample"),
                     lambda: svc.ask("q", source_id="f" * 32)):
            with self.assertRaises(WorkspaceExpired):
                call()

    def test_ttl_expiry_and_lru_cap(self):
        svc = make_service()
        svc.config.workspace_ttl_seconds = 60
        old = svc.import_zip(repo("alpha"), "a.zip")
        svc._workspaces[old["source_id"]].last_access = \
            time.monotonic() - 61
        with self.assertRaises(WorkspaceExpired):
            svc.workspace(source_id=old["source_id"])

        svc.config.workspace_ttl_seconds = 1800
        svc.config.workspace_max_count = 2
        first = svc.import_zip(repo("one"), "1.zip")
        second = svc.import_zip(repo("two"), "2.zip")
        # Touch first so second is least recently used.
        svc.workspace(source_id=first["source_id"])
        third = svc.import_zip(repo("three"), "3.zip")
        with self.assertRaises(WorkspaceExpired):
            svc.workspace(source_id=second["source_id"])
        svc.workspace(source_id=first["source_id"])
        svc.workspace(source_id=third["source_id"])
        self.assertLessEqual(len(svc._workspaces), 2)

    def test_concurrency_guard_rejects_when_saturated(self):
        svc = make_service()
        self.assertTrue(svc._extract_sem.acquire(blocking=False))
        self.assertTrue(svc._extract_sem.acquire(blocking=False))
        try:
            with self.assertRaises(ImportFailure) as ctx:
                with svc._guarded(svc._extract_sem, "import",
                                  timeout=0.01):
                    pass
            self.assertEqual(ctx.exception.status, 429)
            self.assertEqual(ctx.exception.code, "server_busy")
        finally:
            svc._extract_sem.release()
            svc._extract_sem.release()

    def test_local_index_total_caps_from_limits(self):
        svc = make_service(import_max_files=1)
        with self.assertRaises(ImportFailure) as ctx:
            svc.index("app")
        self.assertEqual(ctx.exception.status, 413)
        svc = make_service(import_max_total_text_bytes=10)
        with self.assertRaises(ImportFailure) as ctx:
            svc.index("sample_repo")
        self.assertEqual(ctx.exception.status, 413)
        svc = make_service(import_max_entries=2)
        with self.assertRaises(ImportFailure) as ctx:
            svc.index("sample_repo")
        self.assertEqual(ctx.exception.status, 413)


class TestSecretFiltering(unittest.TestCase):
    def test_secret_dirs_at_every_segment(self):
        for path in ("credentials/app.py", "a/credentials/b.py",
                     "secrets/config.md", ".aws/config.txt",
                     "x/.ssh/notes.txt", "private/app.py",
                     "a/private/b.py", "cert.pem.py", "key.pem.bak",
                     "api_key.txt", "my-token-notes.md",
                     "passwords.md", "service-account-prod.json",
                     ".env.production", "config/.env"):
            self.assertEqual(skip_reason(path), "secret", path)
        for path in ("auth.py", "token.py", "secrets.py",
                     "shop/cart.py", "config.py"):
            self.assertIsNone(skip_reason(path), path)

    def test_secret_top_folder_not_stripped(self):
        for top in ("credentials", "secrets", "private", ".aws"):
            data = make_zip([(f"{top}/app.py", "x = 1\n")])
            with self.assertRaises(ImportFailure) as ctx:
                extract_zip(data, limits())
            self.assertEqual(ctx.exception.code, "no_indexable_files",
                             top)
            self.assertEqual(ctx.exception.skipped["secret"], 1, top)

    def test_content_scan_skips_and_redacts(self):
        aws_key = "AKIA" + "IOSFODNN7EXAMPLE"[:16]
        data = make_zip([
            ("good.py", "def ok():\n    return 1\n"),
            ("aws.py", f'KEY = "{aws_key}"\n'),
            ("key.py", "-----BEGIN RSA PRIVATE KEY-----\nabc\n"),
            ("cfg.py", 'API_KEY = "abcd1234efgh5678"\n'
                       "def use():\n    return API_KEY\n"),
            ("notes.md", "password: hunter2hunter2\nhello\n"),
            ("envref.py", 'import os\napi_key = os.environ["K"]\n'),
        ])
        files, skipped = extract_zip(data, limits())
        self.assertNotIn("aws.py", files)
        self.assertNotIn("key.py", files)
        self.assertIn("[REDACTED]", files["cfg.py"])
        self.assertNotIn("abcd1234efgh5678", files["cfg.py"])
        self.assertIn("[REDACTED]", files["notes.md"])
        self.assertNotIn("hunter2hunter2", files["notes.md"])
        self.assertIn("os.environ", files["envref.py"])
        # 2 dropped + 2 redacted, each counted once.
        self.assertEqual(skipped["secret"], 4)
        # Line numbers preserved through redaction.
        self.assertEqual(len(files["cfg.py"].splitlines()), 3)

    def test_viewer_and_ask_cannot_serve_secrets(self):
        svc = make_service()
        secret_value = "abcd1234efgh5678"
        result = svc.import_zip(make_zip([
            ("cfg.py", f'API_KEY = "{secret_value}"\n'
                       "def zebra_config():\n    return API_KEY\n"),
            ("credentials/hidden.py", "def hidden_fn():\n    pass\n"),
        ]), "x.zip")
        sid = result["source_id"]
        self.assertEqual(result["skipped"]["secret"], 2)
        code = svc.read_file("cfg.py", source_id=sid)
        self.assertNotIn(secret_value, "\n".join(code["lines"]))
        with self.assertRaises(ValueError):
            svc.read_file("credentials/hidden.py", source_id=sid)
        answer = svc.ask("what does zebra_config return", source_id=sid)
        self.assertNotIn(secret_value, answer["text"])

    def test_local_scan_prunes_secret_dirs_and_redacts(self):
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "credentials"))
            with open(os.path.join(td, "credentials", "a.py"), "w") as fh:
                fh.write("def hidden_fn():\n    pass\n")
            with open(os.path.join(td, "cfg.py"), "w") as fh:
                fh.write('PASSWORD = "supersecretvalue1"\n')
            with open(os.path.join(td, "ok.py"), "w") as fh:
                fh.write("def ok():\n    return 1\n")
            detailed = Indexer().scan_detailed(td)
            self.assertEqual(sorted(detailed["files"]),
                             ["cfg.py", "ok.py"])
            self.assertNotIn("supersecretvalue1",
                             detailed["files"]["cfg.py"])
            self.assertEqual(detailed["skipped"]["secret"], 2)

    def test_placeholder_and_reference_not_redacted(self):
        for text in ('API_KEY = "demo-secret-value"',
                     'password = "changeme-please"',
                     "token = secrets.token_urlsafe(32)",
                     "def hash_password(password, salt=None):"):
            cleaned, hit = filter_secret_content(text, "a.py")
            self.assertFalse(hit, text)
            self.assertEqual(cleaned, text)


class TestImporterHardening(unittest.TestCase):
    def test_eocd_entry_count_precheck(self):
        data = bytearray(make_zip([("app.py", "x = 1\n")]))
        pos = data.rfind(b"PK\x05\x06")
        # Declare 5000 entries in the EOCD; precheck must reject
        # before the (lying) central directory is parsed.
        struct.pack_into("<H", data, pos + 8, 5000)
        struct.pack_into("<H", data, pos + 10, 5000)
        with self.assertRaises(ImportFailure) as ctx:
            extract_zip(bytes(data), limits(max_entries=100))
        self.assertEqual(ctx.exception.code, "too_many_entries")

    def test_unicode_format_chars_stripped(self):
        zwsp = "\u200b"
        rlo = "\u202e"
        files, _ = extract_zip(make_zip([
            (f"ap{zwsp}p.py", "x = 1\n"),
            (f"read{rlo}me.md", "# hi\n"),
        ]), limits())
        self.assertEqual(sorted(files), ["app.py", "readme.md"])
        self.assertEqual(sanitize_zip_label(f"re{zwsp}po.zip"),
                         "repo.zip")

    def test_github_total_deadline(self):
        class SlowOpener:
            def open(self, request, timeout=None):
                time.sleep(0.05)
                raise AssertionError("should not be reached twice")

        lim = limits(github_total_timeout_seconds=0.01)
        # First request already exceeds the total budget; the
        # deadline check before it fires only after time passes, so
        # use a metadata+archive pair: sleep in metadata, then the
        # archive request must abort on the deadline.
        calls = []

        class SlowMeta:
            def open(self, request, timeout=None):
                calls.append(request.full_url)
                if len(calls) == 1:
                    time.sleep(0.05)
                    body = b'{"default_branch": "main"}'

                    class Resp:
                        headers = {}
                        status = 200

                        def read(self, n=-1):
                            return body

                        def geturl(self):
                            return request.full_url

                        def __enter__(self):
                            return self

                        def __exit__(self, *exc):
                            return False
                    return Resp()
                raise AssertionError("archive fetch past deadline")

        with self.assertRaises(ImportFailure) as ctx:
            fetch_github_archive("acme", "widgets", None, lim,
                                 opener=SlowMeta())
        self.assertEqual(ctx.exception.code, "github_timeout")
        self.assertEqual(len(calls), 1)
        self.assertTrue(SlowOpener)  # silence linter


class TestFailClosedHosted(unittest.TestCase):
    def test_vercel_env_implies_public_demo(self):
        old = {k: os.environ.get(k) for k in ("VERCEL", "PUBLIC_DEMO")}
        try:
            os.environ["VERCEL"] = "1"
            os.environ.pop("PUBLIC_DEMO", None)
            self.assertTrue(Config().public_demo)
            os.environ["PUBLIC_DEMO"] = "0"
            self.assertFalse(Config().public_demo)
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


class TestEvaluatorAnswerOnly(unittest.TestCase):
    def test_keywords_must_be_in_answer_text(self):
        chunk = Chunk(file="shop/cart.py", start_line=1, end_line=2,
                      text="SAVE10 discount 499", symbol="apply_discount")

        class Harness:
            def ask(self, question, chunks, top_k=5):
                return {"text": "See [shop/cart.py:1-2]",
                        "citations": ["shop/cart.py:1-2"],
                        "checks": [{"ok": True}], "verified": True,
                        "provider": "mock", "attempts": 1}

        result = evaluate(Harness(), [chunk], dataset=[{
            "q": "coupon?", "file": "shop/cart.py",
            "keywords": ["SAVE10", "499"]}])
        # Chunk text contains the keywords; the answer does not.
        self.assertEqual(result["passed"], 0)
        self.assertEqual(result["cases"][0]["keywords_found"], [])


try:
    from fastapi.testclient import TestClient
    from app.main import app, reset_rate_limits, service
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False


@unittest.skipUnless(HAS_FASTAPI, "fastapi not installed")
class TestAPISecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def setUp(self):
        reset_rate_limits()
        self._public_demo = service.config.public_demo
        self._trust_proxy = service.config.trust_proxy
        self._body_cap = service.config.max_request_body_bytes
        self._rate = service.config.rate_limit_enabled

    def tearDown(self):
        service.config.public_demo = self._public_demo
        service.config.trust_proxy = self._trust_proxy
        service.config.max_request_body_bytes = self._body_cap
        service.config.rate_limit_enabled = self._rate
        reset_rate_limits()

    def test_health_and_review_do_not_leak(self):
        imported = self.client.post(
            "/api/import/zip",
            files={"file": ("secret-label.zip", repo("alpha"),
                            "application/zip")})
        self.assertEqual(imported.status_code, 200)
        source_id = imported.json()["source_id"]
        health = self.client.get("/api/health")
        self.assertNotIn(source_id, health.text)
        self.assertNotIn("secret-label", health.text)
        review = self.client.post("/api/review", json={
            "diff": "+eval(x)\n", "source_id": source_id},
            headers={"X-Source-Id": source_id})
        self.assertEqual(review.status_code, 200)
        self.assertNotIn("source", review.json())
        self.assertNotIn(source_id, review.text)

    def test_security_headers_everywhere(self):
        for resp in (self.client.get("/api/health"),
                     self.client.get("/"),
                     self.client.get("/api/workspace"),
                     self.client.post("/api/ask",
                                      json={"question": "q"})):
            self.assertIn("frame-ancestors 'none'",
                          resp.headers["content-security-policy"])
            self.assertEqual(resp.headers["x-content-type-options"],
                             "nosniff")
            self.assertEqual(resp.headers["referrer-policy"],
                             "no-referrer")
            self.assertEqual(resp.headers["x-frame-options"], "DENY")
        self.assertEqual(
            self.client.get("/api/health").headers["cache-control"],
            "no-store")

    def test_docs_disabled_in_public_demo(self):
        service.config.public_demo = True
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(self.client.get(path).status_code, 404,
                             path)
        self.assertIn("strict-transport-security",
                      self.client.get("/api/health").headers)

    def test_body_size_cap_declared_and_streamed(self):
        service.config.max_request_body_bytes = 100
        resp = self.client.post(
            "/api/ask", json={"question": "x" * 500})
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(resp.json()["detail"]["code"],
                         "request_too_large")

        def chunks():
            yield b'{"question": "'
            yield b"x" * 500
            yield b'"}'

        resp = self.client.post(
            "/api/ask", content=chunks(),
            headers={"Content-Type": "application/json"})
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(resp.json()["detail"]["code"],
                         "request_too_large")

    def test_rate_limit_and_proxy_trust(self):
        # Evaluate burst is 10; the 11th from one IP is 429.
        for _ in range(10):
            self.assertEqual(
                self.client.post("/api/evaluate").status_code, 409)
        resp = self.client.post("/api/evaluate")
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.json()["detail"]["code"], "rate_limited")
        self.assertIn("retry-after", resp.headers)
        # Spoofed X-Forwarded-For is ignored without trust: still 429.
        resp = self.client.post(
            "/api/evaluate",
            headers={"X-Forwarded-For": "203.0.113.9"})
        self.assertEqual(resp.status_code, 429)
        # Behind a trusted proxy, a different forwarded IP is a
        # different bucket.
        service.config.trust_proxy = True
        resp = self.client.post(
            "/api/evaluate",
            headers={"X-Forwarded-For": "203.0.113.9, 10.0.0.1"})
        self.assertEqual(resp.status_code, 409)
        # Disabled buckets (local tests) never 429.
        service.config.rate_limit_enabled = False
        reset_rate_limits()
        for _ in range(12):
            self.assertEqual(
                self.client.post("/api/evaluate").status_code, 409)

    def test_header_preferred_and_conflicts_rejected(self):
        imported = self.client.post("/api/import/sample")
        source_id = imported.json()["source_id"]
        ok = self.client.post(
            "/api/ask", json={"question": "how is the password hashed"},
            headers={"X-Source-Id": source_id})
        self.assertEqual(ok.status_code, 200)
        conflict = self.client.post(
            "/api/ask",
            json={"question": "q", "source_id": "other"},
            headers={"X-Source-Id": source_id})
        self.assertEqual(conflict.status_code, 400)
        self.assertEqual(conflict.json()["detail"]["code"],
                         "source_id_mismatch")


if __name__ == "__main__":
    unittest.main()
