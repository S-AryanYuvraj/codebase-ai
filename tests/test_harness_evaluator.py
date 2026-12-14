"""Harness and evaluator tests.

The retry test uses a fake model that first cites a line range that
does not exist, then cites a real one. That is the whole point of the
loop: a failed citation check must send the answer back, not ship it.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.agents import Indexer, Reviewer
from app.evaluator import evaluate
from app.golden import GOLDEN
from app.harness import Harness, Planner, Tools
from app.llm import LLMClient
from app.config import Config

ROOT = os.path.join(os.path.dirname(__file__), "..")
SAMPLE = os.path.join(ROOT, "sample_repo")


def sample_chunks():
    chunks, _files = Indexer().scan(SAMPLE)
    return chunks


class FakeLLM:
    """Returns a bad citation first, a real one after that."""

    def __init__(self):
        self.calls = 0

    def answer(self, question, scored):
        self.calls += 1
        if self.calls == 1:
            return "Trust me [shop/cart.py:900-910]", "fake-model"
        top = scored[0].chunk
        return f"See the code [{top.citation}]", "fake-model"


class AlwaysBadLLM:
    def answer(self, question, scored):
        return "Made up [shop/cart.py:900-910]", "fake-model"


class PlannerTests(unittest.TestCase):
    def test_plan_for_question(self):
        plan = [name for name, _why in Planner().plan(
            "How does apply_discount work?")]
        self.assertEqual(
            plan,
            ["search_code", "read_chunk", "answer", "verify_citations"])

    def test_plan_for_locate_question_lists_files(self):
        plan = [name for name, _why in Planner().plan(
            "Where is the discount code defined?")]
        self.assertEqual(plan[0], "list_files")

    def test_plan_is_capped(self):
        plan = Planner().plan("where are the tests, review the diff " * 20)
        self.assertLessEqual(len(plan), 8)


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.chunks = sample_chunks()
        self.tools = Tools(self.chunks, reviewer=Reviewer())

    def test_list_files(self):
        files = self.tools.list_files()
        names = [f["file"] for f in files]
        self.assertIn("shop/cart.py", names)
        self.assertIn("shop/payments.py", names)

    def test_search_and_read_chunk(self):
        scored = self.tools.search_code("SAVE10 coupon discount")
        self.assertTrue(scored)
        chunk = self.tools.read_chunk(scored[0].chunk.citation)
        self.assertIsNotNone(chunk)
        self.assertEqual(chunk.file, scored[0].chunk.file)

    def test_read_chunk_refuses_unknown_citation(self):
        self.assertIsNone(self.tools.read_chunk("shop/cart.py:900-910"))
        self.assertIsNone(self.tools.read_chunk("../../etc/passwd:1-2"))
        self.assertIsNone(self.tools.read_chunk("not a citation"))

    def test_run_checks_executes_nothing(self):
        checks = self.tools.run_checks()
        self.assertEqual(checks["chunks"], len(self.chunks))
        self.assertIn("no code was executed", checks["note"])

    def test_review_tool(self):
        review = self.tools.review_diff(
            '+++ b/shop/pay.py\n@@ -1,1 +1,2 @@\n import os\n'
            '+API_KEY = "demo-secret-value"\n')
        rules = [f.rule for f in review.findings]
        self.assertIn("hardcoded-secret", rules)


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.chunks = sample_chunks()

    def test_ask_returns_trace_and_verified_citation(self):
        harness = Harness(LLMClient(Config(llm_provider="mock")),
                          reviewer=Reviewer())
        result = harness.ask(
            "How does apply_discount handle the SAVE10 coupon?",
            self.chunks)
        self.assertTrue(result["verified"])
        self.assertEqual(result["attempts"], 1)
        actors = [entry["actor"] for entry in result["trace"]]
        self.assertEqual(actors[0], "Planner")
        self.assertIn("Checker", actors)
        self.assertIn("search_code", result["tools_used"])

    def test_failed_citation_retries(self):
        fake = FakeLLM()
        harness = Harness(fake, reviewer=Reviewer())
        result = harness.ask("How does the SAVE10 discount work?",
                             self.chunks)
        self.assertEqual(fake.calls, 2)
        self.assertEqual(result["attempts"], 2)
        self.assertTrue(result["verified"])
        actions = [entry["action"] for entry in result["trace"]]
        self.assertIn("retry", actions)

    def test_always_bad_model_falls_back_labelled(self):
        harness = Harness(AlwaysBadLLM(), reviewer=Reviewer())
        result = harness.ask("How does the SAVE10 discount work?",
                             self.chunks)
        self.assertEqual(result["provider"],
                         "mock (citation retry failed)")
        self.assertTrue(result["verified"])
        self.assertLessEqual(result["attempts"], 3)


class EvaluatorTests(unittest.TestCase):
    def test_golden_set_has_30_cases(self):
        self.assertEqual(len(GOLDEN), 30)
        for item in GOLDEN:
            self.assertTrue(item["q"])
            self.assertTrue(item["file"].startswith("shop/"))
            self.assertTrue(item["keywords"])

    def test_evaluate_measures_metrics(self):
        harness = Harness(LLMClient(Config(llm_provider="mock")),
                          reviewer=Reviewer())
        result = evaluate(harness, sample_chunks())
        self.assertEqual(result["dataset_size"], 30)
        self.assertEqual(result["passed"] + len(result["failures"]), 30)
        for key in ("answer_accuracy", "citation_precision",
                    "citation_recall", "checker_pass_rate"):
            self.assertGreaterEqual(result[key], 0.0)
            self.assertLessEqual(result[key], 1.0)
        self.assertGreater(result["latency_ms"]["avg"], 0)
        self.assertTrue(result["fallback"])
        for failure in result["failures"]:
            self.assertTrue(failure["failure"])


if __name__ == "__main__":
    unittest.main()
