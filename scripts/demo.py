"""Demo: index sample_repo, ask questions, review a diff.
Prints only measured counts/timings from this run. No API key needed:
the configured provider is Gemini, and without GEMINI_API_KEY the answer
comes from the labelled local extractive fallback. Set GEMINI_API_KEY in
the environment for a real model answer.
Run from repo root:  python3 scripts/demo.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.config import Config
from app.service import CodebaseService
from app.store import InMemoryStore, MemoryCache

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

SAMPLE_DIFF = """diff --git a/shop/pay.py b/shop/pay.py
--- a/shop/pay.py
+++ b/shop/pay.py
@@ -1,2 +1,5 @@
 import os
+API_KEY = "demo-secret-value"
+def charge(amount):
+    print("charging", amount)  # TODO remove
"""


def main():
    svc = CodebaseService(config=Config.from_env(), store=InMemoryStore(),
                          cache=MemoryCache())
    svc.config.index_root = ROOT
    idx = svc.index(os.path.join(ROOT, "sample_repo"))
    print(f"Indexed {idx['files_scanned']} files -> {idx['chunks']} chunks "
          f"in {idx['elapsed_ms']} ms")

    for question in [
            "How does apply_discount handle the SAVE10 coupon?",
            "How is the password hashed and verified?"]:
        ans = svc.ask(question)
        print(f"\nQ: {question}")
        print(ans["text"])
        print(f"provider={ans['provider']} retrieved={ans['retrieved']} "
              f"citations={ans['citations']} verified={ans['verified']} "
              f"elapsed_ms={ans['elapsed_ms']}")
        print("trace: " + " -> ".join(
            e["actor"] + ":" + e["action"] for e in ans["trace"]))
        assert ans["verified"], "Checker rejected demo answer citations"

    review = svc.review(SAMPLE_DIFF)
    print(f"\nReview: {review['summary']} ({review['elapsed_ms']} ms)")
    for f in review["findings"]:
        print(f"  [{f['severity']}] {f['file']}:{f['line']} "
              f"{f['rule']}: {f['message']}")
    result = svc.evaluate()
    print(f"\nEvaluator: {result['passed']}/{result['dataset_size']} passed, "
          f"citation precision {result['citation_precision']:.2f}, "
          f"recall {result['citation_recall']:.2f}, "
          f"checker pass {result['checker_pass_rate']:.2f}, "
          f"p50 {result['latency_ms']['p50']} ms, "
          f"providers {result['providers']}")
    for failure in result["failures"]:
        print(f"  fail: {failure['question']} ({failure['failure']})")
    print("\nDemo OK: all answer citations passed the Checker.")


if __name__ == "__main__":
    main()
