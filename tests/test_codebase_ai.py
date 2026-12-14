"""Stdlib unittest style: runs under both `python -m unittest` and pytest,
with zero third-party deps for the core agents."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.agents import Checker, Indexer, Retriever, Reviewer
from app.config import Config
from app.llm import LLMClient, build_prompt, mock_answer
from app.models import Chunk
from app.service import CodebaseService
from app.store import (InMemoryStore, MemoryCache, SQLiteStore,
                       make_cache, make_store)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SAMPLE = os.path.join(ROOT, "sample_repo")


class TestIndexer(unittest.TestCase):
    def test_chunks_have_real_line_ranges(self):
        chunks, files = Indexer().scan(SAMPLE)
        self.assertGreaterEqual(files, 3)
        self.assertTrue(chunks)
        for c in chunks:
            self.assertGreaterEqual(c.start_line, 1)
            self.assertGreaterEqual(c.end_line, c.start_line)
            path = os.path.join(SAMPLE, c.file)
            with open(path) as fh:
                lines = fh.read().splitlines()
            self.assertEqual("\n".join(lines[c.start_line - 1:c.end_line])
                             .rstrip(), c.text)

    def test_symbol_chunking_finds_function(self):
        chunks, _ = Indexer().scan(SAMPLE)
        symbols = {c.symbol for c in chunks}
        self.assertIn("apply_discount", symbols)
        self.assertIn("hash_password", symbols)

    def test_missing_dir_raises(self):
        with self.assertRaises(ValueError):
            Indexer().scan(os.path.join(ROOT, "does-not-exist"))


class TestRetriever(unittest.TestCase):
    def setUp(self):
        self.chunks, _ = Indexer().scan(SAMPLE)

    def test_discount_question_hits_cart(self):
        hits = Retriever(self.chunks).search("how does the discount coupon work")
        self.assertTrue(hits)
        self.assertTrue(hits[0].chunk.file.endswith("cart.py"))

    def test_password_question_hits_auth(self):
        hits = Retriever(self.chunks).search("password hashing salt")
        self.assertTrue(hits[0].chunk.file.endswith("auth.py"))

    def test_no_match_returns_empty(self):
        self.assertEqual(Retriever(self.chunks).search("kubernetes helm"), [])


class TestChecker(unittest.TestCase):
    def setUp(self):
        self.chunks, _ = Indexer().scan(SAMPLE)
        self.checker = Checker(self.chunks)

    def test_real_citation_passes(self):
        c = self.chunks[0]
        _, checks = self.checker.verify(f"See [{c.citation}] for details.")
        self.assertTrue(checks[0].ok)

    def test_fabricated_citation_flagged(self):
        _, checks = self.checker.verify("Trust me [shop/cart.py:900-950].")
        self.assertFalse(checks[0].ok)

    def test_no_citation_flagged_unsupported(self):
        citations, checks = self.checker.verify("It just works somehow.")
        self.assertEqual(citations, [])
        self.assertFalse(checks[0].ok)


class TestReviewer(unittest.TestCase):
    DIFF = """diff --git a/app/pay.py b/app/pay.py
--- a/app/pay.py
+++ b/app/pay.py
@@ -1,2 +1,6 @@
 import os
+API_KEY = "demo-secret-value"
+def charge(amount):
+    print("charging", amount)
+    return eval(amount)
"""

    def test_flags_secret_eval_print_and_missing_tests(self):
        review = Reviewer().review(self.DIFF)
        rules = {f.rule for f in review.findings}
        self.assertTrue({"hardcoded-secret", "eval-exec", "debug-print",
                         "missing-tests"} <= rules)
        self.assertEqual(review.files_changed, ["app/pay.py"])
        self.assertEqual(review.additions, 4)

    def test_clean_diff_with_tests_has_no_findings(self):
        diff = ("diff --git a/app/x.py b/app/x.py\n--- a/app/x.py\n"
                "+++ b/app/x.py\n@@ -1 +1,2 @@\n+x = 1\n"
                "diff --git a/tests/test_x.py b/tests/test_x.py\n"
                "--- a/tests/test_x.py\n+++ b/tests/test_x.py\n"
                "@@ -1 +1,2 @@\n+assert x == 1\n")
        self.assertEqual(Reviewer().review(diff).findings, [])


class TestLLM(unittest.TestCase):
    def test_mock_provider_cites(self):
        chunks, _ = Indexer().scan(SAMPLE)
        scored = Retriever(chunks).search("discount coupon")
        text, provider = LLMClient(Config(llm_provider="mock")).answer(
            "discount?", scored)
        self.assertEqual(provider, "mock")
        self.assertIn("[shop/cart.py:", text)

    def test_missing_key_falls_back_to_mock(self):
        cfg = Config(llm_provider="gemini", gemini_api_key="")
        text, provider = LLMClient(cfg).answer("q", [])
        self.assertIn("mock", provider)

    def test_prompt_contains_citations(self):
        chunk = Chunk("a.py", 1, 2, "x = 1", "x")
        from app.models import ScoredChunk
        prompt = build_prompt("what is x", [ScoredChunk(chunk, 1.0)])
        self.assertIn("[a.py:1-2]", prompt)
        self.assertIn("x = 1", mock_answer("q", [ScoredChunk(chunk, 1.0)]))


class TestStoreAndService(unittest.TestCase):
    def test_sqlite_roundtrip(self):
        chunks, _ = Indexer().scan(SAMPLE)
        store = SQLiteStore(":memory:")
        store.replace_all(chunks)
        self.assertEqual(store.stats()["chunks"], len(chunks))
        self.assertEqual(len(store.all_chunks()), len(chunks))

    def test_service_end_to_end_verified_answer(self):
        svc = CodebaseService(
            config=Config(llm_provider="mock", index_root=ROOT),
            store=InMemoryStore(), cache=MemoryCache())
        idx = svc.index(SAMPLE)
        self.assertGreater(idx["chunks"], 0)
        ans = svc.ask("how does apply_discount handle the SAVE10 coupon",
                      source_id=idx["source_id"])
        self.assertTrue(ans["verified"], ans)
        self.assertTrue(any("cart.py" in c for c in ans["citations"]))
        again = svc.ask("how does apply_discount handle the SAVE10 coupon",
                        source_id=idx["source_id"])
        self.assertTrue(again["cached"])

    def test_index_outside_root_rejected(self):
        svc = CodebaseService(
            config=Config(llm_provider="mock", index_root=SAMPLE),
            store=InMemoryStore(), cache=MemoryCache())
        with self.assertRaises(ValueError):
            svc.index(ROOT)


class TestSecurityBoundaries(unittest.TestCase):
    """Regression tests for the audit fixes: symlink escape, stale cache,
    reversed citations, provider-error leakage, config defaults."""

    def _service(self, root):
        return CodebaseService(
            config=Config(llm_provider="mock", index_root=root),
            store=InMemoryStore(), cache=MemoryCache())

    def test_symlink_file_and_dir_cannot_escape_index_root(self):
        with tempfile.TemporaryDirectory() as td:
            inside = os.path.join(td, "inside")
            outside = os.path.join(td, "outside")
            os.makedirs(inside)
            os.makedirs(outside)
            with open(os.path.join(outside, "secret.py"), "w") as fh:
                fh.write("def outside_secret():\n    return 'marker'\n")
            with open(os.path.join(inside, "ok.py"), "w") as fh:
                fh.write("def ok():\n    return 1\n")
            os.symlink(outside, os.path.join(inside, "linkdir"))
            os.symlink(os.path.join(outside, "secret.py"),
                       os.path.join(inside, "linkfile.py"))
            svc = self._service(inside)
            idx = svc.index(".")
            self.assertEqual([f["file"] for f in idx["files"]],
                             ["ok.py"])
            code = svc.read_file("ok.py", source_id=idx["source_id"])
            self.assertNotIn("outside_secret", "\n".join(code["lines"]))
            with self.assertRaises(ValueError):
                svc.index("linkdir")
            with self.assertRaises(ValueError):
                svc.index("../outside")

    def test_env_and_hidden_files_not_indexed(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, ".env.txt"), "w") as fh:
                fh.write("token value here\n")
            os.makedirs(os.path.join(td, ".hidden"))
            with open(os.path.join(td, ".hidden", "x.py"), "w") as fh:
                fh.write("def hidden_fn():\n    pass\n")
            with open(os.path.join(td, "visible.py"), "w") as fh:
                fh.write("def visible_fn():\n    pass\n")
            chunks, files = Indexer().scan(td)
            self.assertEqual(files, 1)
            self.assertEqual({c.symbol for c in chunks}, {"visible_fn"})

    def test_broken_symlink_does_not_crash_scan(self):
        with tempfile.TemporaryDirectory() as td:
            os.symlink(os.path.join(td, "missing.py"),
                       os.path.join(td, "broken.py"))
            chunks, files = Indexer().scan(td)
            self.assertEqual((chunks, files), ([], 0))

    def test_max_index_files_enforced(self):
        with tempfile.TemporaryDirectory() as td:
            for i in range(3):
                with open(os.path.join(td, f"f{i}.py"), "w") as fh:
                    fh.write("x = 1\n")
            with self.assertRaises(ValueError):
                Indexer(max_files=2).scan(td)

    def test_reversed_and_zero_citations_flagged(self):
        checker = Checker([Chunk("a.py", 1, 20, "x = 1")])
        self.assertFalse(checker.verify("[a.py:10-5]")[1][0].ok)
        self.assertFalse(checker.verify("[a.py:0-5]")[1][0].ok)
        self.assertTrue(checker.verify("[a.py:5-10]")[1][0].ok)

    def test_reindex_invalidates_cached_answer(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "mod.py")
            with open(path, "w") as fh:
                fh.write("def value():\n    return 'first'\n")
            svc = self._service(td)
            first_idx = svc.index(".")
            first = svc.ask("what does value return",
                            source_id=first_idx["source_id"])
            self.assertIn("value", first["text"])
            with open(path, "w") as fh:
                fh.write("def value():\n    return 'second changed'\n")
            second_idx = svc.index(".")
            second = svc.ask("what does value return",
                             source_id=second_idx["source_id"])
            self.assertFalse(second["cached"])

    def test_unknown_provider_labelled_as_mock(self):
        cfg = Config(llm_provider="not-a-provider")
        _, provider = LLMClient(cfg).answer("q", [])
        self.assertEqual(provider, "mock (unknown provider)")

    def test_provider_error_not_leaked_to_caller(self):
        cfg = Config(llm_provider="gemini", gemini_api_key="test-key")
        client = LLMClient(cfg)

        def boom(*args, **kwargs):
            raise RuntimeError("internal detail https://example.invalid/x")

        client._call = boom
        text, provider = client.answer("q", [])
        self.assertEqual(provider, "mock (LLM error)")
        self.assertNotIn("example.invalid", text)

    def test_gemini_is_default_provider(self):
        old = os.environ.pop("LLM_PROVIDER", None)
        try:
            self.assertEqual(Config.from_env().llm_provider, "gemini")
        finally:
            if old is not None:
                os.environ["LLM_PROVIDER"] = old

    def test_unreachable_postgres_and_redis_fall_back_honestly(self):
        store = make_store("postgresql://u:p@127.0.0.1:1/db")
        self.assertEqual(store.kind, "sqlite")
        cache = make_cache("redis://127.0.0.1:1/0")
        self.assertEqual(cache.kind, "memory")

    def test_health_stats_have_no_absolute_paths(self):
        svc = self._service(ROOT)
        idx = svc.index("sample_repo")
        stats = svc.stats()
        # Health must not identify any live workspace.
        for key in ("indexed_path", "source", "source_id", "chunks",
                    "files", "store", "cache"):
            self.assertNotIn(key, stats)
        self.assertNotIn(idx["source_id"], str(stats))
        self.assertNotIn(ROOT, str(stats))
        self.assertFalse(stats["auth_required"])


if __name__ == "__main__":
    unittest.main()
