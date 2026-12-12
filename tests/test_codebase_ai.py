"""Stdlib unittest style: runs under both `python -m unittest` and pytest,
with zero third-party deps for the core agents."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.agents import Checker, Indexer, Retriever, Reviewer
from app.config import Config
from app.llm import LLMClient, build_prompt, mock_answer
from app.models import Chunk
from app.service import CodebaseService
from app.store import InMemoryStore, MemoryCache, SQLiteStore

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
+API_KEY = "sk-live-1234567890"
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
    def test_mock_is_default_and_cites(self):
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
        ans = svc.ask("how does apply_discount handle the SAVE10 coupon")
        self.assertTrue(ans["verified"], ans)
        self.assertTrue(any("cart.py" in c for c in ans["citations"]))
        again = svc.ask("how does apply_discount handle the SAVE10 coupon")
        self.assertTrue(again["cached"])

    def test_index_outside_root_rejected(self):
        svc = CodebaseService(
            config=Config(llm_provider="mock", index_root=SAMPLE),
            store=InMemoryStore(), cache=MemoryCache())
        with self.assertRaises(ValueError):
            svc.index(ROOT)


if __name__ == "__main__":
    unittest.main()
