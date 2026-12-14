"""Import tests: GitHub URL/fetch boundary, ZIP extraction boundary,
workspace source_id semantics, and the HTTP contract.

GitHub is always mocked through an injected opener/fetcher; no test
touches the network.
"""
import io
import os
import stat
import sys
import unittest
import urllib.error
import urllib.request
import warnings
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.config import Config
from app.importer import (ImportFailure, ImportLimits, WorkspaceExpired,
                          _AllowedRedirectHandler, extract_zip,
                          fetch_github_archive, parse_github_url,
                          sanitize_zip_label)
from app.service import CodebaseService
from app.store import InMemoryStore, MemoryCache

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

APP_PY = "def zebra_charge(amount):\n    return amount * 2\n"


def make_zip(entries):
    """entries: list of (name, data) or (name, data, external_attr)."""
    buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for entry in entries:
                name, data = entry[0], entry[1]
                if len(entry) > 2:
                    info = zipfile.ZipInfo(name)
                    info.external_attr = entry[2]
                    zf.writestr(info, data)
                else:
                    zf.writestr(name, data)
    return buf.getvalue()


def repo_zip():
    return make_zip([
        ("widgets-main/app.py", APP_PY),
        ("widgets-main/README.md", "# widgets\n"),
        ("widgets-main/.env", "SECRET=1\n"),
        ("widgets-main/node_modules/dep.js", "var x = 1;\n"),
    ])


def limits(**overrides):
    base = dict(max_archive_bytes=10 * 1024 * 1024,
                max_uncompressed_bytes=25 * 1024 * 1024,
                max_files=500, max_entries=10000,
                max_total_text_bytes=5 * 1024 * 1024,
                max_file_bytes=262144, github_timeout_seconds=10)
    base.update(overrides)
    return ImportLimits(**base)


def make_service(public_demo=False, github_fetcher=None, **config_kw):
    return CodebaseService(
        config=Config(llm_provider="mock", index_root=ROOT,
                      public_demo=public_demo, **config_kw),
        store=InMemoryStore(), cache=MemoryCache(),
        github_fetcher=github_fetcher)


class FakeResponse:
    def __init__(self, body, url, headers=None, status=200):
        self._body = io.BytesIO(body)
        self._url = url
        self.headers = headers or {}
        self.status = status

    def read(self, n=-1):
        return self._body.read(n)

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Routes exact URLs to FakeResponse bodies or exceptions."""

    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        outcome = self.routes[request.full_url]
        if isinstance(outcome, Exception):
            raise outcome
        body, headers = outcome if isinstance(outcome, tuple) \
            else (outcome, {})
        return FakeResponse(body, request.full_url, headers)


def http_error(url, code, headers=None):
    return urllib.error.HTTPError(url, code, "err", headers or {}, None)


class TestParseGitHubUrl(unittest.TestCase):
    def test_valid_forms(self):
        cases = {
            "https://github.com/acme/widgets": ("acme", "widgets", None),
            "https://github.com/acme/widgets.git": ("acme", "widgets", None),
            "https://github.com/acme/widgets/": ("acme", "widgets", None),
            "https://github.com/acme/widgets/tree/main":
                ("acme", "widgets", "main"),
            "https://github.com/acme/widgets/tree/feature/login-fix":
                ("acme", "widgets", "feature/login-fix"),
            "https://github.com/a/b.py/tree/v1.2.3": ("a", "b.py", "v1.2.3"),
        }
        for url, expected in cases.items():
            target = parse_github_url(url)
            self.assertEqual((target.owner, target.repo, target.ref),
                             expected, url)

    def test_ssrf_and_malformed_urls_rejected(self):
        bad = [
            "http://github.com/acme/widgets",               # not https
            "https://localhost/acme/widgets",
            "https://127.0.0.1/acme/widgets",
            "https://api.github.com.evil.example/acme/widgets",
            "https://github.com.evil.example/acme/widgets",
            "https://evilgithub.com/acme/widgets",
            "https://user:pass@github.com/acme/widgets",    # credentials
            "https://github.com:8443/acme/widgets",         # port
            "https://github.com/acme/widgets?tab=readme",   # query
            "https://github.com/acme/widgets#readme",       # fragment
            "https://github.com/acme/widgets/issues",       # extra path
            "https://github.com/acme/widgets/blob/main/app.py",
            "https://github.com/acme",                      # missing repo
            "https://github.com/",                          # missing both
            "https://github.com/acme//tree/main",
            "https://github.com/-acme/widgets",             # bad owner
            "https://github.com/acme--x/widgets",
            "https://github.com/acme/widgets/tree/",        # empty ref
            "https://github.com/acme/widgets/tree/../main",
            "https://github.com/acme/widgets/tree/main..x",
            "https://github.com/acme/widgets/tree/-bad",
            "https://github.com/%2e%2e/widgets",            # encoded
            "git@github.com:acme/widgets.git",              # ssh form
            "github.com/acme/widgets",                      # no scheme
            "",
            "https://github.com/acme/wid gets",
        ]
        for url in bad:
            with self.assertRaises(ImportFailure, msg=url) as ctx:
                parse_github_url(url)
            self.assertEqual(ctx.exception.status, 422, url)
            self.assertEqual(ctx.exception.code, "invalid_github_url", url)


class TestFetchGitHub(unittest.TestCase):
    def test_default_branch_then_zipball(self):
        opener = FakeOpener({
            "https://api.github.com/repos/acme/widgets":
                b'{"default_branch": "main", "private": false}',
            "https://api.github.com/repos/acme/widgets/zipball/main":
                repo_zip(),
        })
        archive, ref = fetch_github_archive(
            "acme", "widgets", None, limits(), opener=opener)
        self.assertEqual(ref, "main")
        self.assertTrue(archive.startswith(b"PK"))
        for request in opener.requests:
            self.assertNotIn("Authorization", request.headers)

    def test_explicit_ref_skips_metadata(self):
        opener = FakeOpener({
            "https://api.github.com/repos/acme/widgets/zipball/"
            "feature/login": repo_zip(),
        })
        _archive, ref = fetch_github_archive(
            "acme", "widgets", "feature/login", limits(), opener=opener)
        self.assertEqual(ref, "feature/login")
        self.assertEqual(len(opener.requests), 1)

    def test_not_found_private_and_rate_limit_mapping(self):
        meta = "https://api.github.com/repos/acme/widgets"
        for code, headers, want_status, want_code in [
                (404, {}, 404, "github_not_found"),
                (403, {"Retry-After": "60"}, 403, "github_rate_limited"),
                (429, {"X-RateLimit-Reset": "1890000000"}, 429,
                 "github_rate_limited"),
                (500, {}, 502, "github_unavailable")]:
            opener = FakeOpener({meta: http_error(meta, code, headers)})
            with self.assertRaises(ImportFailure) as ctx:
                fetch_github_archive("acme", "widgets", None, limits(),
                                     opener=opener)
            self.assertEqual(ctx.exception.status, want_status)
            self.assertEqual(ctx.exception.code, want_code)

    def test_archive_size_cap_declared_and_streamed(self):
        url = "https://api.github.com/repos/acme/widgets/zipball/main"
        small = limits(max_archive_bytes=100)
        declared = FakeOpener({url: (repo_zip(),
                                     {"Content-Length": "99999"})})
        with self.assertRaises(ImportFailure) as ctx:
            fetch_github_archive("acme", "widgets", "main", small,
                                 opener=declared)
        self.assertEqual((ctx.exception.status, ctx.exception.code),
                         (413, "archive_too_large"))
        streamed = FakeOpener({url: b"x" * 5000})
        with self.assertRaises(ImportFailure) as ctx:
            fetch_github_archive("acme", "widgets", "main", small,
                                 opener=streamed)
        self.assertEqual(ctx.exception.status, 413)

    def test_timeout_mapping(self):
        url = "https://api.github.com/repos/acme/widgets/zipball/main"
        for outcome in (urllib.error.URLError(TimeoutError()),
                        TimeoutError()):
            opener = FakeOpener({url: outcome})
            with self.assertRaises(ImportFailure) as ctx:
                fetch_github_archive("acme", "widgets", "main", limits(),
                                     opener=opener)
            self.assertEqual((ctx.exception.status, ctx.exception.code),
                             (504, "github_timeout"))

    def test_redirect_to_evil_host_blocked(self):
        handler = _AllowedRedirectHandler()
        request = urllib.request.Request(
            "https://api.github.com/repos/acme/widgets/zipball/main")
        for evil in ("https://evil.example/archive.zip",
                     "http://codeload.github.com/acme/widgets/zip/main",
                     "https://codeload.github.com.evil.example/x",
                     "https://user@codeload.github.com/x",
                     "https://codeload.github.com:8443/x"):
            with self.assertRaises(ImportFailure) as ctx:
                handler.redirect_request(request, None, 302, "Found",
                                         {}, evil)
            self.assertEqual(ctx.exception.code,
                             "github_redirect_blocked", evil)
        allowed = handler.redirect_request(
            request, None, 302, "Found", {},
            "https://codeload.github.com/acme/widgets/legacy.zip/main")
        self.assertIn("codeload.github.com", allowed.full_url)

    def test_final_url_off_allowlist_blocked(self):
        url = "https://api.github.com/repos/acme/widgets/zipball/main"

        class EvilOpener:
            def open(self, request, timeout=None):
                return FakeResponse(repo_zip(),
                                    "https://evil.example/archive.zip")

        with self.assertRaises(ImportFailure) as ctx:
            fetch_github_archive("acme", "widgets", "main", limits(),
                                 opener=EvilOpener())
        self.assertEqual(ctx.exception.code, "github_redirect_blocked")
        self.assertTrue(url)  # silence linter; url documents the route


class TestExtractZip(unittest.TestCase):
    def test_strips_common_top_folder_and_counts_skips(self):
        files, skipped = extract_zip(repo_zip(), limits())
        self.assertEqual(sorted(files), ["README.md", "app.py"])
        self.assertEqual(skipped["secret"], 1)
        self.assertEqual(skipped["vendor"], 1)

    def test_no_strip_when_root_file_present(self):
        data = make_zip([("top.py", APP_PY), ("pkg/mod.py", APP_PY)])
        files, _ = extract_zip(data, limits())
        self.assertEqual(sorted(files), ["pkg/mod.py", "top.py"])

    def test_zip_slip_absolute_drive_backslash_skipped(self):
        data = make_zip([
            ("good.py", APP_PY),
            ("../evil.py", APP_PY),
            ("pkg/../../evil2.py", APP_PY),
            ("/abs.py", APP_PY),
            ("C:/drive.py", APP_PY),
            ("dir\\evil3.py", APP_PY),
        ])
        files, skipped = extract_zip(data, limits())
        self.assertEqual(sorted(files), ["good.py"])
        self.assertEqual(skipped["unsafe_path"], 5)

    def test_symlink_and_special_entries_skipped(self):
        symlink = (stat.S_IFLNK | 0o777) << 16
        fifo = (stat.S_IFIFO | 0o644) << 16
        data = make_zip([
            ("good.py", APP_PY),
            ("link.py", "/etc/passwd", symlink),
            ("pipe.py", "", fifo),
        ])
        files, skipped = extract_zip(data, limits())
        self.assertEqual(sorted(files), ["good.py"])
        self.assertEqual(skipped["symlink"], 1)
        self.assertEqual(skipped["special"], 1)

    def test_secret_binary_vendor_hidden_archive_unsupported(self):
        data = make_zip([
            ("app.py", APP_PY),
            (".env.local", "SECRET=1\n"),
            ("cert.pem", "key material\n"),
            ("id_rsa", "key material\n"),
            ("credentials.json", "{}\n"),
            ("deploy.key", "key material\n"),
            ("binary.py", b"x = 1\x00\x01\n"),
            ("latin.py", "caf\xe9 = 1\n".encode("latin-1")),
            ("vendor/lib.py", APP_PY),
            ("dist/bundle.js", "var x = 1;\n"),
            (".github/workflows/ci.py", APP_PY),
            ("lib/bundle.zip", b"PK\x03\x04"),
            ("logo.png", b"\x89PNG"),
        ])
        files, skipped = extract_zip(data, limits())
        self.assertEqual(sorted(files), ["app.py"])
        self.assertEqual(skipped["secret"], 5)
        self.assertEqual(skipped["binary"], 2)
        self.assertEqual(skipped["vendor"], 2)
        self.assertEqual(skipped["hidden"], 1)
        self.assertEqual(skipped["archive"], 1)
        self.assertEqual(skipped["unsupported"], 1)

    def test_common_folder_strip_cannot_launder_skipped_dirs(self):
        for top, reason in (("node_modules", "vendor"),
                            (".hidden", "hidden"),
                            ("dist", "vendor")):
            data = make_zip([(f"{top}/app.py", APP_PY)])
            with self.assertRaises(ImportFailure) as ctx:
                extract_zip(data, limits())
            self.assertEqual(ctx.exception.code, "no_indexable_files")
            self.assertEqual(ctx.exception.skipped[reason], 1, top)

    def test_duplicate_paths_skipped(self):
        data = make_zip([("repo/app.py", APP_PY),
                         ("repo/app.py", "def other():\n    pass\n")])
        files, skipped = extract_zip(data, limits())
        self.assertEqual(files["app.py"], APP_PY)
        self.assertEqual(skipped["duplicate"], 1)

    def test_encrypted_archive_rejected(self):
        raw = bytearray(make_zip([("app.py", APP_PY)]))
        # Set the encryption flag bit in local + central headers.
        local = raw.find(b"PK\x03\x04")
        raw[local + 6] |= 0x01
        central = raw.find(b"PK\x01\x02")
        raw[central + 8] |= 0x01
        with self.assertRaises(ImportFailure) as ctx:
            extract_zip(bytes(raw), limits())
        self.assertEqual((ctx.exception.status, ctx.exception.code),
                         (422, "encrypted_zip"))

    def test_zip_bomb_ratio_rejected(self):
        data = make_zip([("bomb.py", b"0" * 2_000_000)])
        with self.assertRaises(ImportFailure) as ctx:
            extract_zip(data, limits())
        self.assertEqual((ctx.exception.status, ctx.exception.code),
                         (413, "zip_bomb_suspected"))

    def test_caps(self):
        cases = [
            # (data, limits, code)
            (repo_zip(), limits(max_archive_bytes=10),
             "archive_too_large"),
            (make_zip([("a.py", APP_PY * 50)]),
             limits(max_uncompressed_bytes=100),
             "uncompressed_too_large"),
            (make_zip([("a.py", APP_PY), ("b.py", APP_PY),
                       ("c.py", APP_PY)]),
             limits(max_entries=2), "too_many_entries"),
            (make_zip([("a.py", APP_PY), ("b.py", APP_PY)]),
             limits(max_files=1), "too_many_files"),
            (make_zip([("a.py", APP_PY)]),
             limits(max_total_text_bytes=10), "total_text_too_large"),
        ]
        for data, lim, code in cases:
            with self.assertRaises(ImportFailure, msg=code) as ctx:
                extract_zip(data, lim)
            self.assertEqual(ctx.exception.status, 413, code)
            self.assertEqual(ctx.exception.code, code)

    def test_per_file_cap_skips_not_fails(self):
        data = make_zip([("big.py", APP_PY * 100), ("app.py", APP_PY)])
        files, skipped = extract_zip(data, limits(max_file_bytes=200))
        self.assertEqual(sorted(files), ["app.py"])
        self.assertEqual(skipped["too_large"], 1)

    def test_invalid_and_empty_archives(self):
        with self.assertRaises(ImportFailure) as ctx:
            extract_zip(b"this is not a zip", limits())
        self.assertEqual((ctx.exception.status, ctx.exception.code),
                         (422, "invalid_zip"))
        data = make_zip([("logo.png", b"\x89PNG"), (".env", "S=1\n")])
        with self.assertRaises(ImportFailure) as ctx:
            extract_zip(data, limits())
        self.assertEqual((ctx.exception.status, ctx.exception.code),
                         (422, "no_indexable_files"))
        self.assertEqual(ctx.exception.skipped["secret"], 1)

    def test_label_sanitized(self):
        self.assertEqual(sanitize_zip_label("../../etc/passwd.zip"),
                         "passwd.zip")
        self.assertEqual(sanitize_zip_label("C:\\tmp\\repo.zip"),
                         "repo.zip")
        self.assertEqual(sanitize_zip_label(""), "upload.zip")
        self.assertEqual(sanitize_zip_label(None), "upload.zip")


class TestServiceWorkspaces(unittest.TestCase):
    def test_zip_import_ask_file_workspace_review(self):
        svc = make_service()
        result = svc.import_zip(repo_zip(), "widgets.zip")
        self.assertEqual(result["source"],
                         {"type": "zip", "label": "widgets.zip",
                          "url": None, "ref": None})
        self.assertEqual(result["path"], "widgets.zip")
        self.assertEqual(result["files_scanned"], 2)
        self.assertGreater(result["chunks"], 0)
        self.assertEqual(result["skipped"]["secret"], 1)
        self.assertEqual(result["skipped"]["total"], 2)
        source_id = result["source_id"]
        self.assertTrue(source_id)

        workspace = svc.workspace(source_id=source_id)
        # source_id is handed out only by the import response.
        self.assertNotIn("source_id", workspace)
        self.assertNotIn("source_id", result["workspace"])
        self.assertEqual([f["file"] for f in workspace["files"]],
                         ["README.md", "app.py"])
        answer = svc.ask("how does zebra_charge work",
                         source_id=source_id)
        self.assertTrue(answer["verified"])
        self.assertEqual(answer["source"]["type"], "zip")
        code = svc.read_file("app.py", source_id=source_id)
        self.assertIn("zebra_charge", "\n".join(code["lines"]))
        with self.assertRaises(ValueError):
            svc.read_file(".env", source_id=source_id)
        review = svc.review("+++ b/x.py\n@@ -1 +1 @@\n+eval(x)\n",
                            source_id=source_id)
        self.assertTrue(review["findings"])
        self.assertNotIn("source", review)
        self.assertNotIn("source_id", review)

    def test_evaluator_refuses_non_sample(self):
        svc = make_service()
        result = svc.import_zip(repo_zip(), "widgets.zip")
        with self.assertRaises(ImportFailure) as ctx:
            svc.evaluate(source_id=result["source_id"])
        self.assertEqual((ctx.exception.status, ctx.exception.code),
                         (409, "evaluator_sample_only"))
        # No source_id at all: workspace_expired, never a guess.
        with self.assertRaises(WorkspaceExpired):
            svc.evaluate()
        # The imported workspace is untouched by the refusal.
        self.assertEqual(
            svc.workspace(source_id=result["source_id"])["source"]
            ["type"], "zip")

    def test_source_mismatch_expires_everywhere(self):
        svc = make_service(public_demo=True)
        result = svc.import_zip(repo_zip(), "widgets.zip")
        stale = "0" * 32
        for call in (lambda: svc.ask("q", source_id=stale),
                     lambda: svc.ask("q"),
                     lambda: svc.workspace(source_id=stale),
                     lambda: svc.workspace(),
                     lambda: svc.read_file("app.py", source_id=stale),
                     lambda: svc.read_file("app.py"),
                     lambda: svc.evaluate(source_id=stale),
                     lambda: svc.evaluate(),
                     # The old fixed sample id means nothing now.
                     lambda: svc.ask("q", source_id="sample")):
            with self.assertRaises(WorkspaceExpired):
                call()
        # Review is independent: stale/absent source still reviews,
        # and echoes no source information.
        review = svc.review("+eval(x)\n", source_id=stale)
        self.assertTrue(review["findings"])
        self.assertNotIn("source", review)
        self.assertNotIn("source_id", review)
        # The real workspace still works afterwards.
        self.assertTrue(svc.ask(
            "how does zebra_charge work",
            source_id=result["source_id"])["verified"])

    def test_fresh_instance_never_substitutes_sample(self):
        imported = make_service(public_demo=True)
        source_id = imported.import_zip(repo_zip(), "w.zip")["source_id"]
        fresh = make_service(public_demo=True)
        for call in (lambda: fresh.ask("q", source_id=source_id),
                     lambda: fresh.workspace(source_id=source_id),
                     lambda: fresh.read_file("app.py",
                                             source_id=source_id),
                     lambda: fresh.evaluate(source_id=source_id),
                     lambda: fresh.ask("q")):
            with self.assertRaises(WorkspaceExpired):
                call()
        # No sample was auto-indexed behind the client's back.
        self.assertEqual(len(fresh._workspaces), 0)

    def test_sample_gets_unique_source_id_each_time(self):
        svc = make_service(public_demo=True)
        with self.assertRaises(WorkspaceExpired):
            svc.ask("how is the password hashed")
        first = svc.import_sample()
        second = svc.import_sample()
        self.assertNotEqual(first["source_id"], "sample")
        self.assertNotEqual(first["source_id"], second["source_id"])
        self.assertEqual(first["source"]["type"], "sample")
        for result in (first, second):
            answer = svc.ask("how is the password hashed",
                             source_id=result["source_id"])
            self.assertTrue(answer["verified"])
            self.assertNotIn("source_id", answer)
            self.assertEqual(
                svc.evaluate(source_id=result["source_id"])
                ["dataset_size"], 30)

    def test_import_sample_response_shape(self):
        svc = make_service()
        zip_result = svc.import_zip(repo_zip(), "w.zip")
        result = svc.import_sample()
        self.assertTrue(result["source_id"])
        self.assertNotEqual(result["source_id"], "sample")
        self.assertEqual(result["source"]["type"], "sample")
        self.assertEqual(result["path"], "sample_repo")
        self.assertNotIn("source_id", result["workspace"])
        names = [f["file"] for f in result["files"]]
        self.assertIn("shop/cart.py", names)
        # Boot/sample import does not clobber the earlier import.
        self.assertTrue(svc.ask(
            "how does zebra_charge work",
            source_id=zip_result["source_id"])["verified"])

    def test_github_import_with_fake_fetcher(self):
        calls = []

        def fetcher(owner, repo, ref, lim):
            calls.append((owner, repo, ref))
            return repo_zip(), ref or "main"

        svc = make_service(github_fetcher=fetcher)
        result = svc.import_github("https://github.com/acme/widgets")
        self.assertEqual(calls, [("acme", "widgets", None)])
        self.assertEqual(result["source"],
                         {"type": "github", "label": "acme/widgets",
                          "url": "https://github.com/acme/widgets/tree/main",
                          "ref": "main"})
        self.assertEqual(result["path"], "acme/widgets")
        self.assertEqual([f["file"] for f in result["files"]],
                         ["README.md", "app.py"])
        with self.assertRaises(ImportFailure):
            svc.import_github("https://evil.example/acme/widgets")
        self.assertEqual(len(calls), 1)  # fetcher never reached

    def test_local_index_source_and_evaluator_guard(self):
        svc = make_service()
        result = svc.index("sample_repo")
        self.assertEqual(result["source"]["type"], "sample")
        self.assertNotEqual(result["source_id"], "sample")
        self.assertEqual(
            svc.evaluate(source_id=result["source_id"])
            ["dataset_size"], 30)
        local = svc.index("app")
        self.assertEqual(local["source"]["type"], "local")
        with self.assertRaises(ImportFailure) as ctx:
            svc.evaluate(source_id=local["source_id"])
        self.assertEqual(ctx.exception.code, "evaluator_sample_only")

    def test_empty_workspace_evaluate_is_409_not_metrics(self):
        svc = make_service()  # nothing imported, no auto sample
        with self.assertRaises(ImportFailure) as ctx:
            svc.evaluate()
        self.assertEqual((ctx.exception.status, ctx.exception.code),
                         (409, "workspace_expired"))

    def test_config_import_limits_validated(self):
        with self.assertRaises(ValueError):
            Config(import_max_files=0)
        cfg = Config(import_max_files=7)
        self.assertEqual(ImportLimits.from_config(cfg).max_files, 7)


try:
    from fastapi.testclient import TestClient
    from app.main import app, reset_rate_limits, service
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False


@unittest.skipUnless(HAS_FASTAPI, "fastapi not installed")
class TestImportAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def setUp(self):
        reset_rate_limits()
        self._fetcher = service.github_fetcher
        self._public_demo = service.config.public_demo
        self._archive_cap = service.config.import_max_archive_bytes
        self._api_key = service.config.app_api_key

    def tearDown(self):
        service.github_fetcher = self._fetcher
        service.config.public_demo = self._public_demo
        service.config.import_max_archive_bytes = self._archive_cap
        service.config.app_api_key = self._api_key
        reset_rate_limits()

    def upload(self, data=None, filename="widgets.zip"):
        return self.client.post(
            "/api/import/zip",
            files={"file": (filename, data or repo_zip(),
                            "application/zip")})

    def test_sample_import_and_source_id_flow(self):
        # The frontend posts an empty JSON object; no body also works.
        resp = self.client.post("/api/import/sample", json={})
        self.assertEqual(resp.status_code, 200)
        resp = self.client.post("/api/import/sample")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        source_id = body["source_id"]
        self.assertTrue(source_id)
        self.assertNotEqual(source_id, "sample")
        self.assertEqual(body["source"]["type"], "sample")
        self.assertEqual(body["path"], "sample_repo")
        self.assertIn("shop/cart.py",
                      [f["file"] for f in body["files"]])
        self.assertIn("skipped", body)
        self.assertNotIn("source_id", body["workspace"])
        headers = {"X-Source-Id": source_id}
        # Header is the preferred transport; query still works.
        workspace = self.client.get("/api/workspace", headers=headers)
        self.assertEqual(workspace.json()["source"]["type"], "sample")
        self.assertNotIn("source_id", workspace.json())
        workspace = self.client.get(
            "/api/workspace", params={"source_id": source_id})
        self.assertEqual(workspace.status_code, 200)
        self.assertEqual(self.client.get("/api/workspace").status_code,
                         409)
        code = self.client.get(
            "/api/file", params={"path": "shop/cart.py"},
            headers=headers)
        self.assertEqual(code.status_code, 200)
        # Evaluate: header, body id and query id work; absent is 409.
        for kwargs in ({"headers": headers},
                       {"json": {"source_id": source_id}},
                       {"params": {"source_id": source_id}}):
            result = self.client.post("/api/evaluate", **kwargs)
            self.assertEqual(result.status_code, 200, kwargs)
            self.assertEqual(result.json()["dataset_size"], 30)
            self.assertNotIn("source_id", result.json())
        self.assertEqual(self.client.post("/api/evaluate").status_code,
                         409)
        mismatch = self.client.post(
            "/api/evaluate", json={"source_id": source_id},
            params={"source_id": "other"})
        self.assertEqual(mismatch.status_code, 400)
        mismatch = self.client.post(
            "/api/evaluate", headers={"X-Source-Id": "other"},
            json={"source_id": source_id})
        self.assertEqual(mismatch.status_code, 400)

    def test_zip_import_flow_and_expiry(self):
        resp = self.upload()
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        source_id = body["source_id"]
        self.assertEqual(body["source"],
                         {"type": "zip", "label": "widgets.zip",
                          "url": None, "ref": None})
        self.assertEqual(body["files_scanned"], 2)
        self.assertEqual(body["skipped"]["secret"], 1)
        self.assertNotIn("source_id", body["workspace"])

        answer = self.client.post("/api/ask", json={
            "question": "how does zebra_charge work",
            "source_id": source_id})
        self.assertEqual(answer.status_code, 200)
        self.assertTrue(answer.json()["verified"])
        code = self.client.get("/api/file", params={
            "path": "app.py", "source_id": source_id})
        self.assertEqual(code.status_code, 200)
        self.assertIn("zebra_charge", "\n".join(code.json()["lines"]))

        # Evaluator refuses the zip workspace, by body and by query;
        # with no source_id it is workspace_expired instead.
        for kwargs in ({"json": {"source_id": source_id}},
                       {"params": {"source_id": source_id}}):
            result = self.client.post("/api/evaluate", **kwargs)
            self.assertEqual(result.status_code, 409, kwargs)
            self.assertEqual(result.json()["detail"]["code"],
                             "evaluator_sample_only")
        result = self.client.post("/api/evaluate")
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()["detail"]["code"],
                         "workspace_expired")

        # A stale source_id is 409 workspace_expired everywhere.
        stale = "f" * 32
        expired = [
            self.client.get("/api/workspace",
                            params={"source_id": stale}),
            self.client.get("/api/file", params={
                "path": "app.py", "source_id": stale}),
            self.client.post("/api/ask", json={
                "question": "q", "source_id": stale}),
            self.client.post("/api/evaluate",
                             json={"source_id": stale}),
        ]
        for resp in expired:
            self.assertEqual(resp.status_code, 409)
            self.assertEqual(resp.json()["detail"]["code"],
                             "workspace_expired")

    def test_zip_rejections(self):
        bad = self.upload(data=b"not a zip", filename="bad.zip")
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(bad.json()["detail"]["code"], "invalid_zip")
        missing = self.client.post("/api/import/zip", files={})
        self.assertEqual(missing.status_code, 422)
        service.config.import_max_archive_bytes = 10
        too_big = self.upload()
        self.assertEqual(too_big.status_code, 413)
        self.assertEqual(too_big.json()["detail"]["code"],
                         "archive_too_large")

    def test_github_import_mocked_and_invalid(self):
        service.github_fetcher = (
            lambda owner, repo, ref, lim: (repo_zip(), ref or "main"))
        resp = self.client.post("/api/import/github", json={
            "url": "https://github.com/acme/widgets/tree/feature/login"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["source"]["label"], "acme/widgets")
        self.assertEqual(body["source"]["ref"], "feature/login")
        self.assertEqual(body["path"], "acme/widgets")

        for url in ("https://localhost/acme/widgets",
                    "http://github.com/acme/widgets",
                    "https://api.github.com.evil.example/acme/widgets"):
            resp = self.client.post("/api/import/github",
                                    json={"url": url})
            self.assertEqual(resp.status_code, 422, url)
            self.assertEqual(resp.json()["detail"]["code"],
                             "invalid_github_url")

        def not_found(owner, repo, ref, lim):
            raise ImportFailure(404, "github_not_found", "nope")

        service.github_fetcher = not_found
        resp = self.client.post("/api/import/github", json={
            "url": "https://github.com/acme/missing"})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json()["detail"]["code"],
                         "github_not_found")

    def test_public_demo_import_allowed_and_not_replaced(self):
        service.config.public_demo = True
        resp = self.upload()
        self.assertEqual(resp.status_code, 200)
        source_id = resp.json()["source_id"]
        headers = {"X-Source-Id": source_id}
        # Asking without a source_id is 409, never the zip or sample.
        bare = self.client.post("/api/ask", json={
            "question": "how does zebra_charge work"})
        self.assertEqual(bare.status_code, 409)
        answer = self.client.post("/api/ask", json={
            "question": "how does zebra_charge work"}, headers=headers)
        self.assertEqual(answer.status_code, 200)
        self.assertNotIn("source_id", answer.json())
        self.assertTrue(any("app.py" in c
                            for c in answer.json()["citations"]))
        # A later sample import (page boot) must not clobber the zip.
        sample = self.client.post("/api/import/sample")
        self.assertEqual(sample.status_code, 200)
        self.assertNotEqual(sample.json()["source_id"], source_id)
        workspace = self.client.get("/api/workspace", headers=headers)
        self.assertEqual(workspace.json()["source"]["type"], "zip")
        self.assertEqual(self.client.get("/api/workspace").status_code,
                         409)

    def test_import_endpoints_require_api_key_when_configured(self):
        service.config.app_api_key = "test-app-key"
        self.assertEqual(self.client.post(
            "/api/import/sample").status_code, 401)
        self.assertEqual(self.client.post(
            "/api/import/github",
            json={"url": "https://github.com/acme/widgets"}
        ).status_code, 401)
        self.assertEqual(self.upload().status_code, 401)
        ok = self.client.post("/api/import/sample",
                              headers={"X-API-Key": "test-app-key"})
        self.assertEqual(ok.status_code, 200)


if __name__ == "__main__":
    unittest.main()
