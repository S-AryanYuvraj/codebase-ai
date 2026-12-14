"""Evaluator: run the golden set through the harness and score it.

Metrics are measured at run time on the indexed sample repo. Nothing
here is a fixed claim. With no LLM key the answers come from the
labelled extractive fallback, and the result says so.
"""
import time

from .golden import GOLDEN


def _percentile(values, pct):
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1,
                max(0, int(round(pct / 100 * len(ordered))) - 1))
    return ordered[index]


def evaluate(harness, chunks, dataset=None):
    dataset = dataset if dataset is not None else GOLDEN
    cases = []
    latencies = []
    total_citations = 0
    verified_citations = 0
    expected_file_hits = 0
    checker_passes = 0
    passed = 0
    providers = {}

    for item in dataset:
        started = time.perf_counter()
        result = harness.ask(item["q"], chunks, top_k=5)
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        latencies.append(elapsed)
        providers[result["provider"]] = providers.get(
            result["provider"], 0) + 1

        citations = result.get("citations", [])
        checks = result.get("checks", [])
        total_citations += len(citations)
        verified_citations += sum(1 for c in checks if c.get("ok"))
        if result.get("verified"):
            checker_passes += 1
        cited_files = [c.rsplit(":", 1)[0] for c in citations]
        # Strict: the expected file must be the top citation, not
        # buried in the tail of the retrieved list.
        file_hit = bool(cited_files) and cited_files[0] == item["file"]
        if file_hit:
            expected_file_hits += 1

        # Keywords must appear in the answer text itself. Searching
        # the cited chunk text too would credit answers that never
        # mention the keyword (the chunk almost always contains it).
        haystack = result.get("text", "").lower()
        keyword_hits = [k for k in item["keywords"]
                        if k.lower() in haystack]
        keyword_ratio = (len(keyword_hits) / len(item["keywords"])
                         if item["keywords"] else 1.0)
        case_pass = bool(file_hit and keyword_ratio >= 0.5
                         and result.get("verified"))
        if case_pass:
            passed += 1
        reasons = []
        if not file_hit:
            reasons.append("expected file was not the top citation")
        if keyword_ratio < 0.5:
            reasons.append("answer missed expected keywords")
        if not result.get("verified"):
            reasons.append("citation check failed")
        cases.append({
            "question": item["q"],
            "expected_file": item["file"],
            "cited_files": cited_files,
            "citations": citations,
            "keywords_expected": item["keywords"],
            "keywords_found": keyword_hits,
            "verified": bool(result.get("verified")),
            "provider": result["provider"],
            "attempts": result.get("attempts", 1),
            "latency_ms": elapsed,
            "passed": case_pass,
            "failure": "; ".join(reasons),
        })

    total = len(dataset) or 1
    failures = [c for c in cases if not c["passed"]]
    return {
        "dataset_size": len(dataset),
        "passed": passed,
        "answer_accuracy": round(passed / total, 4),
        "citation_precision": round(
            verified_citations / total_citations, 4)
        if total_citations else 0.0,
        "citation_recall": round(expected_file_hits / total, 4),
        "checker_pass_rate": round(checker_passes / total, 4),
        "latency_ms": {
            "avg": round(sum(latencies) / total, 2) if latencies else 0.0,
            "p50": _percentile(latencies, 50),
            "p95": _percentile(latencies, 95),
        },
        "providers": providers,
        "fallback": any(p.startswith("mock") for p in providers),
        "failures": failures,
        "cases": cases,
        "note": ("Measured just now on the indexed sample repo. "
                 "Fallback answers are extractive, not model output."
                 if any(p.startswith("mock") for p in providers)
                 else "Measured just now on the indexed sample repo."),
    }
