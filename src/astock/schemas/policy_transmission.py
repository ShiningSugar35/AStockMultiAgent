"""Evidence-bound observations inside existing policy and industry role artifacts."""

from __future__ import annotations

import re
from datetime import date, datetime
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from astock.schemas.web_tools import WebToolRequest


def _bounded_fact_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    digest = sha256(text.encode()).hexdigest()[:16]
    # Preserve both the subject and the specific qualifier or question at the end.
    prefix = (limit - 20) * 2 // 3
    suffix = limit - prefix - 20
    return f"{text[:prefix]}…{text[-suffix:]} [{digest}]"


def policy_fact_scope(scope: str) -> str:
    return _bounded_fact_text(" ".join(scope.split()), 240)


def policy_public_fact_search(
    request_id: str, scope: str, missing_fact: str, fresh_after: datetime,
) -> WebToolRequest:
    """Project an actionable public gap into the shared Web operation contract."""
    fact = " ".join(missing_fact.split())
    if not fact:
        raise ValueError("policy recovery needs a specific public fact")
    scope = policy_fact_scope(scope)
    search_fact = fact if len(fact) <= 150 else f"{fact[:100]}…{fact[-48:]}"
    return WebToolRequest(
        request_id=request_id, operation="SEARCH", requested_capability="web.authoritative_fact",
        evidence_scope=scope, expected_fact=_bounded_fact_text(fact, 1000),
        query=f"{scope[:80]} {search_fact}",
        fresh_after=fresh_after,
    )


class EvidenceQuote(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    evidence_id: str = Field(min_length=1)
    excerpt: str = Field(min_length=1, max_length=2000)


class PolicyEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event: Literal[
        "PROPOSED", "SIGNED", "PUBLISHED", "EFFECTIVE", "IMPLEMENTATION_OBSERVED",
        "DISBURSEMENT_OBSERVED", "CASH_RECEIPT_OBSERVED", "ENFORCEMENT_OBSERVED",
    ]
    occurred_on: date | None = None
    source: EvidenceQuote
    validated_claim_id: str | None = Field(
        default=None, min_length=1, exclude_if=lambda v: v is None,
    )

    @model_validator(mode="after")
    def cash_receipt_needs_a_dated_fact(self) -> PolicyEvent:
        if self.event == "CASH_RECEIPT_OBSERVED" and (
            self.occurred_on is None or not self.validated_claim_id
        ):
            raise ValueError("cash receipt needs a dated validated fact")
        return self


class PolicyResponsibility(BaseModel):
    """Role described by a dated original in this jurisdiction and measure."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    jurisdiction: str = Field(min_length=1)
    actor: str = Field(min_length=1)
    source_name: str | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)
    responsibility: str = Field(min_length=1)
    function: Literal[
        "AUTHORITY", "FUNDING_SOURCE", "BUDGET_ALLOCATION", "DISBURSEMENT",
        "IMPLEMENTATION", "ELIGIBILITY", "OVERSIGHT",
    ]
    source_date: date
    source: EvidenceQuote

    @model_validator(mode="after")
    def actor_is_named(self) -> PolicyResponsibility:
        if (self.source_name or self.actor) not in self.source.excerpt:
            raise ValueError("responsibility requires a source naming the actor")
        return self


class PolicyMeasure(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    measure: str = Field(min_length=1)
    issuer: str = Field(min_length=1)
    executor: str | None = Field(default=None, min_length=1)
    applies_to: str = Field(min_length=1)
    instrument: Literal["FISCAL", "CREDIT", "REGULATORY", "OTHER"]
    tool: str = Field(min_length=1)
    funding_source: str | None = None
    responsibilities: tuple[PolicyResponsibility, ...] = Field(
        default=(), max_length=24, exclude_if=lambda v: not v,
    )
    stage: Literal[
        "PROPOSED", "ANNOUNCED", "IMPLEMENTING", "DISBURSED", "CASH_RECEIVED", "ENFORCED", "UNKNOWN"
    ]
    events: tuple[PolicyEvent, ...] = Field(min_length=1, max_length=16)
    counterevidence: tuple[EvidenceQuote, ...] = Field(default=(), max_length=8)
    invalidation_condition: str = Field(min_length=1)

    @model_validator(mode="after")
    def stage_has_observation(self) -> PolicyMeasure:
        required = {
            "PROPOSED": "PROPOSED", "ANNOUNCED": "PUBLISHED",
            "IMPLEMENTING": "IMPLEMENTATION_OBSERVED", "DISBURSED": "DISBURSEMENT_OBSERVED",
            "CASH_RECEIVED": "CASH_RECEIPT_OBSERVED", "ENFORCED": "ENFORCEMENT_OBSERVED",
        }.get(self.stage)
        if required and not any(event.event == required for event in self.events):
            raise ValueError("policy stage lacks the corresponding observation")
        return self

    def citations(self) -> tuple[EvidenceQuote, ...]:
        return (
            tuple(event.source for event in self.events)
            + tuple(role.source for role in self.responsibilities) + self.counterevidence
        )


class ObservedLag(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    minimum_days: int = Field(ge=0)
    maximum_days: int = Field(ge=0)
    sample: str = Field(min_length=1)
    validated_claim_id: str = Field(min_length=1)
    observation_start: date
    observation_end: date
    source: EvidenceQuote

    @model_validator(mode="after")
    def ordered(self) -> ObservedLag:
        if self.minimum_days > self.maximum_days or self.observation_start > self.observation_end:
            raise ValueError("invalid observed lag or sample period")
        return self


class TransmissionLink(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    driver: str = Field(min_length=1)
    outcome: Literal[
        "CAPACITY", "ORDERS", "PRICE", "COST", "INVENTORY", "CASH_FLOW",
        "FINANCING_COST", "DISCOUNT_RATE", "EXCHANGE_RATE",
    ]
    business_scope: str = Field(min_length=1)
    condition: str = Field(min_length=1)
    observation: str = Field(min_length=1)
    status: Literal["OBSERVED", "INFERENCE", "UNKNOWN", "CONFLICTED"]
    sources: tuple[EvidenceQuote, ...] = Field(default=(), max_length=8)
    counterevidence: tuple[EvidenceQuote, ...] = Field(default=(), max_length=8)
    lag: ObservedLag | None = None

    @model_validator(mode="after")
    def grounded(self) -> TransmissionLink:
        if self.status != "UNKNOWN" and not self.sources:
            raise ValueError("identified transmission requires evidence for its premises")
        if self.status == "OBSERVED" and self.observation not in {s.excerpt for s in self.sources}:
            raise ValueError("observed transmission must quote the observation verbatim")
        if self.status == "CONFLICTED" and not self.counterevidence:
            raise ValueError("conflicted transmission requires counterevidence")
        return self

    def citations(self) -> tuple[EvidenceQuote, ...]:
        return self.sources + self.counterevidence + ((self.lag.source,) if self.lag else ())


class OperatingDependency(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["SUPPLIER", "CHANNEL", "APPROVAL"]
    dependency: str = Field(min_length=1)
    alternative: str | None = Field(default=None, min_length=1)
    substitution_constraint: str = Field(min_length=1)
    source: EvidenceQuote


def contains_complete_statement(original: str, statement: str) -> bool:
    """Match actual sentence/line boundaries in the frozen Evidence text."""
    # At either edge, a dot immediately followed by a digit can belong to a decimal.
    decimal_guard = r"(?!(?<=\.)\d)"
    boundary = r"(?:^|(?<=[.!?。！？\r\n]))" + decimal_guard + r"[ \t]*"
    end = decimal_guard if statement[-1] in ".!?。！？" else r"(?=[ \t]*(?:[\r\n]|$))"
    return re.search(boundary + re.escape(statement) + end, original) is not None


class AttributedExpectation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    institution: str = Field(min_length=1)
    author: str | None = None
    published_on: date
    forecast_period: str = Field(min_length=1)
    forecast_or_opinion: str = Field(min_length=1)
    source: EvidenceQuote

    @model_validator(mode="after")
    def attributed_words(self) -> AttributedExpectation:
        quote = self.source.excerpt
        if (
            not contains_complete_statement(quote, self.forecast_or_opinion)
            or self.forecast_period not in self.forecast_or_opinion
        ):
            raise ValueError("attributed forecast and period must be quoted verbatim")
        if self.author:
            byline = (
                r"(?:^|[\n;；|])\s*(?:作者|分析师|署名|author(?:ed by)?|analyst|by)"
                r"\s*[:：]?\s*"
            )
            if not re.search(byline + re.escape(self.author) + r"(?!\w)", quote, re.I):
                raise ValueError("attributed author needs a literal byline in the source")
        return self

