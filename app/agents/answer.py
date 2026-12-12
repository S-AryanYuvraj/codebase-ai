"""Answer agent: retrieve -> LLM (or mock) -> Checker verifies citations."""
from ..llm import LLMClient
from ..models import Answer
from .checker import Checker
from .retriever import Retriever


class AnswerAgent:
    def __init__(self, llm=None):
        self.llm = llm or LLMClient()

    def answer(self, question, chunks, top_k=5):
        scored = Retriever(chunks).search(question, top_k=top_k)
        text, provider = self.llm.answer(question, scored)
        citations, checks = Checker(chunks).verify(text)
        return Answer(question=question, text=text, citations=citations,
                      checks=checks, provider=provider,
                      retrieved=len(scored))
