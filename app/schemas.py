"""Pydantic schemas for LLM judge inputs and structured verdicts."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

FitValue = Literal["yes", "maybe", "no"]
EvidenceSource = Literal["website", "news", "wikipedia"]


class EvidenceItem(BaseModel):
    """A single factual claim supporting the fit verdict and its source signal."""

    claim: str = Field(
        ...,
        min_length=1,
        description=(
            "Specific claim grounded strictly in the cited signal, "
            "explaining fit reasoning."
        ),
    )
    source: EvidenceSource = Field(
        ...,
        description="The succeeded signal this claim came from: website, news, or wikipedia.",
    )


class JudgeVerdict(BaseModel):
    """Structured JSON output schema returned by Gemini."""

    fit: FitValue = Field(
        ...,
        description="Whether the company is a good fit: yes, maybe, or no.",
    )
    confidence: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Confidence score between 0 and 1. Lower when evidence is weak or missing.",
    )
    evidence: list[EvidenceItem] = Field(
        default_factory=list,
        description="List of claims citing only succeeded signals, explaining the reasoning.",
    )
    follow_up_question: str = Field(
        ...,
        description="Specific follow-up question to resolve missing information or verify fit.",
    )


class JudgeResult(BaseModel):
    """Wrapper result returned by judge_company (never raises)."""

    status: Literal["ok", "failed"]
    verdict: JudgeVerdict | None = None
    signals_succeeded: int = 0
    error: str | None = None
    duration_ms: int = 0
