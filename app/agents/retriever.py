"""Retriever agent: TF-IDF scoring over chunks (no length
normalisation, so it is not cosine similarity). No ML dependencies;
identifier-aware tokenization splits snake_case and camelCase so a question
like "discount" matches `apply_discount` and `applyDiscount`.
"""
import math
import re
from collections import Counter

from ..models import ScoredChunk

STOP = {"the", "a", "an", "is", "are", "how", "what", "where", "does", "do",
        "in", "of", "to", "for", "and", "or", "this", "that", "it", "on"}


def tokenize(text):
    words = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text)
    tokens = []
    for w in words:
        # Split snake_case, camelCase, and letter/digit boundaries so
        # "SAVE10" yields both "save10" (whole word, below) and "save".
        if any(ch.isdigit() for ch in w):
            tokens.append(w.lower())
        for part in re.split(r"_|(?<=[a-z])(?=[A-Z])|(?<=[A-Za-z])(?=[0-9])", w):
            p = part.lower()
            if len(p) > 1 and p not in STOP:
                tokens.append(p)
    return tokens


class Retriever:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self._tf = [Counter(tokenize(c.text + " " + c.symbol + " " + c.file))
                    for c in self.chunks]
        df = Counter()
        for tf in self._tf:
            df.update(tf.keys())
        n = max(len(self.chunks), 1)
        self._idf = {t: math.log((n + 1) / (c + 1)) + 1 for t, c in df.items()}

    def search(self, query, top_k=5):
        q = Counter(tokenize(query))
        if not q or not self.chunks:
            return []
        scored = []
        for chunk, tf in zip(self.chunks, self._tf):
            score = sum(q[t] * (1 + math.log(tf[t])) * self._idf.get(t, 1.0)
                        for t in q if t in tf)
            if score > 0:
                # Symbol-name hit is a strong signal; small explicit boost.
                if any(t in tokenize(chunk.symbol) for t in q):
                    score *= 1.5
                scored.append(ScoredChunk(chunk=chunk, score=round(score, 4)))
        scored.sort(key=lambda s: -s.score)
        if scored:  # drop weak tail matches (e.g. README mentioning a word)
            scored = [s for s in scored if s.score >= 0.3 * scored[0].score]
        return scored[:top_k]
