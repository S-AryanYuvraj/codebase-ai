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
        return [f"{f}:{s}-{e}" for f, s, e in CITATION_RE.findall(text)]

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
            match = any(c.file == f and c.start_line <= start
                        and end <= c.end_line for c in self.chunks)
            checks.append(CitationCheck(
                citation=cite, ok=match,
                reason="matches indexed chunk" if match
                else "no indexed chunk covers this file/line range"))
        return citations, checks
