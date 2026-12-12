"""Reviewer agent: heuristic PR-diff review. Deterministic rules first
(secrets, eval, bare except, debug prints, TODOs, oversized additions,
code-without-tests); no rule needs an LLM, so review works fully offline.
"""
import re

from ..models import Review, ReviewFinding

RULES = [
    ("high", "hardcoded-secret",
     re.compile(r"(?i)(password|api[_-]?key|secret|token)\s*=\s*['\"][^'\"]{4,}['\"]"),
     "Possible hardcoded credential; move it to an environment variable."),
    ("high", "eval-exec", re.compile(r"\b(eval|exec)\s*\("),
     "eval/exec on dynamic input is a code-injection risk."),
    ("high", "sql-concat",
     re.compile(r"(?i)(select|insert|update|delete)\b.*(\+|%s|f['\"]|\.format\()"),
     "SQL built by string formatting; use parameterized queries."),
    ("medium", "bare-except", re.compile(r"^\s*except\s*:"),
     "Bare except swallows real errors; catch a specific exception."),
    ("low", "debug-print", re.compile(r"\b(print|console\.log)\s*\("),
     "Debug output left in; use logging or remove."),
    ("low", "todo", re.compile(r"\b(TODO|FIXME|XXX)\b"),
     "Unresolved TODO/FIXME in new code."),
]
CODE_EXT = (".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go")


class Reviewer:
    def review(self, diff: str) -> Review:
        review = Review()
        current_file, new_line = "", 0
        for raw in diff.splitlines():
            if raw.startswith("+++ b/"):
                current_file = raw[6:].strip()
                if current_file not in review.files_changed:
                    review.files_changed.append(current_file)
            elif raw.startswith("@@"):
                m = re.search(r"\+(\d+)", raw)
                new_line = int(m.group(1)) if m else 0
            elif raw.startswith("+") and not raw.startswith("+++"):
                review.additions += 1
                code = raw[1:]
                for severity, rule, pattern, msg in RULES:
                    if pattern.search(code):
                        review.findings.append(ReviewFinding(
                            severity, current_file, new_line, rule, msg))
                if len(code) > 120:
                    review.findings.append(ReviewFinding(
                        "low", current_file, new_line, "long-line",
                        f"Line is {len(code)} chars; consider splitting."))
                new_line += 1
            elif raw.startswith("-") and not raw.startswith("---"):
                review.deletions += 1
            elif not raw.startswith("\\"):
                new_line += 1
        code_changed = [f for f in review.files_changed
                        if f.endswith(CODE_EXT) and "test" not in f.lower()]
        tests_changed = [f for f in review.files_changed
                         if "test" in f.lower()]
        if code_changed and not tests_changed:
            review.findings.append(ReviewFinding(
                "medium", code_changed[0], 0, "missing-tests",
                "Code changed but no test file in this diff."))
        counts = {s: sum(1 for f in review.findings if f.severity == s)
                  for s in ("high", "medium", "low")}
        review.summary = (
            f"{len(review.files_changed)} file(s), +{review.additions}/"
            f"-{review.deletions} lines, {len(review.findings)} finding(s): "
            f"{counts['high']} high, {counts['medium']} medium, "
            f"{counts['low']} low.")
        return review
