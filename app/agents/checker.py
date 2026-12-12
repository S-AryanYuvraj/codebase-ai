"""Checker agent: verify every citation in an answer against the index.
A citation is valid only if that exact file+line range is an indexed chunk
(or lies inside one). Anything else is flagged as unsupported — this is the
hallucination guard, and it runs on mock and LLM answers alike.
"""
import re

from ..models import CitationCheck

CITATION_RE = re.compile(r"\[([^\[\]:]+):(\d+)-(\d+)\]")


class Checker:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    def extract(self, text):
        seen, out = set(), []
        for f, s, e in CITATION_RE.findall(text):
            cite = f"{f}:{s}-{e}"
            if cite not in seen:
                seen.add(cite)
                out.append(cite)
        return out

    def verify(self, text):
        citations = self.extract(text)
        if not citations:
            return [], [CitationCheck(
                citation="(none)", ok=False,
                reason="answer contains no citations; unsupported")]
        checks = []
        for cite in citations:
            f, rng = cite.rsplit(":", 1)
            start, end = (int(x) for x in rng.split("-"))
            valid_range = 1 <= start <= end
            match = valid_range and any(
                c.file == f and c.start_line <= start
                and end <= c.end_line for c in self.chunks)
            checks.append(CitationCheck(
                citation=cite, ok=match,
                reason="matches indexed chunk" if match
                else "no indexed chunk covers this file/line range"))
        return citations, checks
