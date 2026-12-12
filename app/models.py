from dataclasses import dataclass, field, asdict


@dataclass
class Chunk:
    file: str
    start_line: int
    end_line: int
    text: str
    symbol: str = ""
    id: int | None = None

    @property
    def citation(self) -> str:
        return f"{self.file}:{self.start_line}-{self.end_line}"

    def to_dict(self):
        return asdict(self)


@dataclass
class ScoredChunk:
    chunk: Chunk
    score: float


@dataclass
class CitationCheck:
    citation: str
    ok: bool
    reason: str


@dataclass
class Answer:
    question: str
    text: str
    citations: list[str] = field(default_factory=list)
    checks: list[CitationCheck] = field(default_factory=list)
    provider: str = "mock"
    retrieved: int = 0

    @property
    def verified(self) -> bool:
        return bool(self.citations) and all(c.ok for c in self.checks)

    def to_dict(self):
        d = asdict(self)
        d["verified"] = self.verified
        return d


@dataclass
class ReviewFinding:
    severity: str  # high | medium | low
    file: str
    line: int
    rule: str
    message: str


@dataclass
class Review:
    findings: list[ReviewFinding] = field(default_factory=list)
    files_changed: list[str] = field(default_factory=list)
    additions: int = 0
    deletions: int = 0
    summary: str = ""

    def to_dict(self):
        return asdict(self)
