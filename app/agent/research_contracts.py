"""模型交付结构。编辑判断保留原文，程序核对结构与引用。"""
from pydantic import BaseModel, ConfigDict, Field, RootModel


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(Contract):
    ref: str
    part: int | None = Field(ge=1)
    quote: str | None
    snapshot_ids: list[str]


class VersionObservation(Contract):
    ref: str
    parts_seen: list[int]
    execution: str
    performance: str
    evidence: list[Evidence]
    comparisons: list[Evidence]
    against: str
    limits: list[str]


class Hypothesis(Contract):
    original: str
    support: str
    against: str
    untested: str
    alternative: str
    next_check: str
    evidence: list[Evidence]


class Lesson(Contract):
    scope_refs: list[str]
    condition: str
    observation: str
    counter: str
    expires_when: str
    next_check: str
    evidence: list[Evidence]


class PositioningSuggestion(Contract):
    before: str
    after: str
    evidence: list[Evidence]
    counter: list[Evidence]


class ReviewSynthesis(Contract):
    conclusion: str
    hypotheses: list[Hypothesis]
    lessons: list[Lesson]
    positioning_suggestions: list[PositioningSuggestion]
    limitations: list[str]


class ReviewObservation(Contract):
    versions: list[VersionObservation]


class ReviewResult(ReviewSynthesis, ReviewObservation):
    pass


class MissingInput(Contract):
    missing_refs: list[str] = Field(min_length=1)
    reason: str


def result_schema(phase):
    outputs = {"complete": ReviewResult, "observe": ReviewObservation, "synthesize": ReviewSynthesis}
    return RootModel[outputs[phase] | MissingInput]
