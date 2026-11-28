"""Opt-in liquidity features for registered regime research panels."""
from __future__ import annotations

import json
import math
import re
import statistics
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from astock.core.hashing import sha256_bytes
from astock.core.metric_registry import LIQUIDITY_AMIHUD, LIQUIDITY_COMMONALITY
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.investor_orchestration.models import StrictModel
from astock.investor_orchestration.utils import content_hash
from astock.market_data.official_calendar import (
    OfficialTradingCalendarConfig,
    latest_expected_daily_close,
    load_official_trading_calendar,
)
from astock.schemas.market import Market
from astock.schemas.reference_data import DailyBarObservation, DatasetReleaseManifest

_CALENDAR = Path(__file__).resolve().parents[3] / "configs" / "official_trading_calendar.yaml"


class LiquiditySeriesSpec(StrictModel):
    """A fixed research cohort; it cannot establish historical market membership."""

    series_id: str = Field(min_length=1)
    family: Literal["liquidity"] = "liquidity"
    metric: Literal["AMIHUD", "LEAVE_ONE_OUT_COMMONALITY"]
    instrument_id: str = Field(pattern=r"^(XSHG|XSHE|BJSE):[0-9]{6}$")
    peer_ids: tuple[str, ...] = Field(default=(), max_length=24)
    window: int = Field(ge=3, le=252)
    minimum_observations: int = Field(ge=3, le=252)
    minimum_amount_cny: Decimal = Field(gt=0, allow_inf_nan=False)
    scale: float = Field(gt=0, allow_inf_nan=False)
    direction: Literal[-1, 1]
    weight: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    metric_definition_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    calendar_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_panel(self) -> LiquiditySeriesSpec:
        common = self.metric == "LEAVE_ONE_OUT_COMMONALITY"
        descriptor = LIQUIDITY_COMMONALITY if common else LIQUIDITY_AMIHUD
        if self.metric_definition_hash != descriptor.definition_hash:
            raise ValueError("liquidity series requires the registered metric definition hash")
        if self.minimum_observations > self.window or self.peer_ids != tuple(sorted(
            set(self.peer_ids)
        )):
            raise ValueError("invalid liquidity observation minimum or duplicate/unsorted peers")
        if self.instrument_id in self.peer_ids or any(
            not re.fullmatch(r"(XSHG|XSHE|BJSE):[0-9]{6}", peer) for peer in self.peer_ids
        ):
            raise ValueError("liquidity peer identities must exclude the measured stock")
        if common and (len(self.peer_ids) < 2 or self.scale != 1):
            raise ValueError("commonality requires two external peers and unit correlation scale")
        if not common and self.peer_ids:
            raise ValueError("a single-instrument impact series does not consume peers")
        return self


def amihud_per_million_cny(
    action_consistent_return: Decimal, raw_amount_cny: Decimal, *, minimum_amount_cny: Decimal,
) -> float | None:
    if not all(item.is_finite() for item in (
        action_consistent_return, raw_amount_cny, minimum_amount_cny,
    )) or minimum_amount_cny <= 0 or raw_amount_cny < minimum_amount_cny:
        return None
    value = float(abs(action_consistent_return) * 1_000_000 / raw_amount_cny)
    return value if math.isfinite(value) else None


def _change_totals(
    impacts: Mapping[str, Mapping[date, float]], sessions: Sequence[date],
) -> dict[date, tuple[Decimal, int]]:
    totals = {}
    for prior, current in zip(sessions, sessions[1:], strict=False):
        changes = [Decimal(str(values[current])) - Decimal(str(values[prior]))
                   for values in impacts.values() if prior in values and current in values]
        totals[current] = sum(changes, Decimal(0)), len(changes)
    return totals


def liquidity_commonality_leave_one_out(
    stock: str, impacts: Mapping[str, Mapping[date, float]], sessions: Sequence[date],
    *, minimum_observations: int, totals: Mapping[date, tuple[Decimal, int]] | None = None,
) -> tuple[float | None, int]:
    """Use the same fixed peers at both dates; each panel sum/count is computed once."""
    if stock not in impacts or len(impacts) < 3 or minimum_observations < 3:
        return None, 0
    aggregates = totals if totals is not None else _change_totals(impacts, sessions)
    target = impacts[stock]
    own, market = [], []
    for prior, current in zip(sessions, sessions[1:], strict=False):
        total, count = aggregates[current]
        if count != len(impacts) or prior not in target or current not in target:
            continue
        change = Decimal(str(target[current])) - Decimal(str(target[prior]))
        own.append(float(change))
        market.append(float((total - change) / (count - 1)))
    n = len(own)
    if n < minimum_observations or aggregates[sessions[-1]][1] != len(impacts):
        return None, n
    if max(own) == min(own) or max(market) == min(market):
        return None, n
    value = statistics.correlation(own, market)
    return (value if math.isfinite(value) else None), n


def _daily_impacts(
    bars: Sequence[DailyBarObservation], sessions: Sequence[date], action_dates: set[date],
    minimum_amount: Decimal,
) -> dict[date, float]:
    by_day = {bar.session_date: bar for bar in bars}
    result = {}
    ordered_actions = sorted(action_dates)
    for prior, current in zip(sessions, sessions[1:], strict=False):
        left, right = by_day.get(prior), by_day.get(current)
        if left is None or right is None or (
            bisect_right(ordered_actions, prior) != bisect_right(ordered_actions, current)
            or right.previous_close != left.close
            or not left.volume or not right.volume or right.amount is None
            or right.amount_unit.value != "CNY"
        ):
            continue
        value = amihud_per_million_cny(
            right.close / left.close - 1, right.amount, minimum_amount_cny=minimum_amount,
        )
        if value is not None:
            result[current] = value
    return result


class LiquidityPanelReader:
    """Invocation-local source/impact caches shared by features for the same panel."""

    def __init__(
        self, state: StateStore, objects: ObjectStore, as_of: datetime, policy_hash: str,
    ) -> None:
        self.state, self.objects, self.as_of = state, objects, as_of
        self.policy_hash = policy_hash
        self.manifests: dict[str, tuple[DatasetReleaseManifest, str]] = {}
        self.impacts: dict[tuple, dict[date, float]] = {}
        self.totals: dict[tuple, dict[date, tuple[Decimal, int]]] = {}
        self.cohort_frozen: bool | None = None
        self.session_calendars: dict[tuple, tuple[date, ...] | None] = {}
        self.calendar: OfficialTradingCalendarConfig | None = None
        self.calendar_hash: str | None = None

    def _registered_parents(
        self, members: Sequence[str], artifact_ids: Sequence[str],
    ) -> tuple[dict[tuple[str, str], DatasetReleaseManifest], dict[str, str]]:
        member_set = set(members)
        if len(artifact_ids) > 2 * len(members) or len(set(artifact_ids)) != len(artifact_ids):
            raise ValueError("duplicate or excess daily/action parents in the liquidity panel")
        parents: dict[tuple[str, str], DatasetReleaseManifest] = {}
        lineage: dict[str, str] = {}
        for identity in sorted(artifact_ids):
            if identity in self.manifests:
                manifest, object_hash = self.manifests[identity]
            else:
                record = self.state.artifact_record(identity)
                if record is None or record["type"] != "DatasetReleaseManifest":
                    raise ValueError("liquidity inputs require registered reference releases")
                object_hash = str(record["object_hash"])
                if self.objects.path_for(object_hash).stat().st_size > 2_097_152:
                    raise ValueError("liquidity manifest exceeds the byte budget")
                manifest = DatasetReleaseManifest.model_validate_json(
                    self.objects.get_bytes(object_hash)
                )
                self.manifests[identity] = manifest, object_hash
            if identity != "market-reference:" + manifest.release_id:
                raise ValueError("liquidity release identity mismatch")
            if manifest.available_to_system_at > self.as_of:
                continue
            key = (manifest.scope_key, manifest.dataset_kind.value)
            if key in parents or key[0] not in member_set or key[1] not in {
                "DAILY_UNADJUSTED", "CORPORATE_ACTION",
            }:
                raise ValueError("liquidity release is outside the frozen panel or duplicated")
            parents[key] = manifest
            lineage[identity] = object_hash
        return parents, lineage

    def _panel_impacts(
        self, spec: LiquiditySeriesSpec, members: Sequence[str],
        parents: dict[tuple[str, str], DatasetReleaseManifest],
        sessions: tuple[date, ...], calendar: OfficialTradingCalendarConfig,
    ) -> tuple[dict[str, dict[date, float]], str | None]:
        from astock.research.reference_outcomes import verified_action_dates
        from astock.technical.registered import load_daily_release

        end = sessions[-1]
        impacts = {}
        for member in members:
            daily = parents[member, "DAILY_UNADJUSTED"]
            action = parents[member, "CORPORATE_ACTION"]
            if any(parent.coverage.status.value != "COMPLETE" for parent in (daily, action)):
                return {}, "PRICE_OR_ACTION_COVERAGE_INCOMPLETE"
            exchange = Market(member.split(":")[0])
            session_key = (exchange, sessions[0], end)
            if session_key not in self.session_calendars:
                self.session_calendars[session_key] = calendar.open_dates(
                    exchange, sessions[0], end,
                )
            if self.session_calendars[session_key] != sessions:
                return {}, "PANEL_SESSION_CALENDARS_DIFFER"
            impact_key = (daily.release_id, action.release_id, sessions, spec.minimum_amount_cny)
            if impact_key not in self.impacts:
                _, bars, _, _ = load_daily_release(
                    self.state, self.objects, daily.release_id, limit=spec.window + 2,
                    max_release_rows=20000,
                )
                action_dates, proof = verified_action_dates(
                    self.state, self.objects, None, member, start=sessions[0], end=end,
                    as_of=self.as_of, max_bars=20000, release_id=action.release_id,
                )
                if (action_dates is None or proof is None
                        or proof["release_id"] != action.release_id):
                    return {}, "FROZEN_ACTION_COVERAGE_UNPROVEN"
                self.impacts[impact_key] = _daily_impacts(
                    bars, sessions, action_dates, spec.minimum_amount_cny,
                )
            impacts[member] = self.impacts[impact_key]
        return impacts, None

    def build(self, spec: LiquiditySeriesSpec, artifact_ids: Sequence[str]) -> dict[str, Any]:
        members = (spec.instrument_id, *spec.peer_ids)
        parents, lineage = self._registered_parents(members, artifact_ids)
        base = {
            "series_id": spec.series_id, "source_artifact_ids": tuple(lineage),
            "source_object_hashes": tuple(lineage.values()),
            "metric_definition_hash": spec.metric_definition_hash,
            "impact_definition_hash": LIQUIDITY_AMIHUD.definition_hash,
            "cohort_size": len(members), "requested_sessions": spec.window,
        }

        def unavailable(reason: str, n: int = 0) -> dict[str, Any]:
            return {**base, "normalized_value": None, "observation_count": n,
                    "status": "INSUFFICIENT_HISTORY" if n else "MISSING", "reason_code": reason}

        if any((member, "DAILY_UNADJUSTED") not in parents for member in members):
            return unavailable("RAW_DAILY_PANEL_INCOMPLETE")
        if any((member, "CORPORATE_ACTION") not in parents for member in members):
            return unavailable("ACTION_COVERAGE_UNAVAILABLE")
        if spec.metric == "LEAVE_ONE_OUT_COMMONALITY" and self.cohort_frozen is None:
            policy = self.state.artifact_record("RegimeFeaturePolicy:" + self.policy_hash)
            self.cohort_frozen = False
            if policy is not None and (
                datetime.fromisoformat(str(policy["created_at"])) <= self.as_of
            ):
                if policy["type"] != "RegimeFeaturePolicy" or content_hash(
                    json.loads(self.objects.get_bytes(policy["object_hash"]))
                ) != self.policy_hash:
                    raise ValueError("invalid frozen liquidity cohort registration")
                self.cohort_frozen = True
        if spec.metric == "LEAVE_ONE_OUT_COMMONALITY" and not self.cohort_frozen:
            return unavailable("PEER_COHORT_NOT_FROZEN_BY_CUTOFF")
        if self.calendar is None:
            self.calendar = load_official_trading_calendar(_CALENDAR)
            self.calendar_hash = sha256_bytes(_CALENDAR.read_bytes())
        if self.calendar_hash != spec.calendar_sha256:
            raise ValueError("liquidity calendar differs from the frozen policy")
        calendar = self.calendar
        market = Market(spec.instrument_id.split(":")[0])
        latest = latest_expected_daily_close(calendar, market, self.as_of)
        if latest is None:
            return unavailable("EXCHANGE_CALENDAR_COVERAGE_UNAVAILABLE")
        end = latest.astimezone(ZoneInfo("Asia/Shanghai")).date()
        # Start on the earliest year covered by this calendar, even near New Year.
        start = max(date(min(calendar.years), 1, 1), end - timedelta(days=3 * spec.window + 31))
        sessions = calendar.open_dates(market, start, end)
        if sessions is None or len(sessions) < spec.window + 2:
            return unavailable("SESSION_WINDOW_INCOMPLETE")
        sessions = sessions[-(spec.window + 2):]
        impacts, reason = self._panel_impacts(spec, members, parents, sessions, calendar)
        if reason is not None:
            return unavailable(reason)

        if spec.metric == "AMIHUD":
            values = [impacts[spec.instrument_id][day] for day in sessions[-spec.window:]
                      if day in impacts[spec.instrument_id]]
            n = len(values)
            current = statistics.median(values) if n >= spec.minimum_observations else None
        else:
            panel_key = (tuple(sorted(lineage)), sessions, spec.minimum_amount_cny)
            if panel_key not in self.totals:
                self.totals[panel_key] = _change_totals(impacts, sessions[1:])
            current, n = liquidity_commonality_leave_one_out(
                spec.instrument_id, impacts, sessions[1:],
                minimum_observations=spec.minimum_observations, totals=self.totals[panel_key],
            )
        if any(end not in values for values in impacts.values()):
            return unavailable("LATEST_SESSION_IMPACT_UNAVAILABLE", n)
        if spec.metric == "LEAVE_ONE_OUT_COMMONALITY" and any(
            sessions[-2] not in values for values in impacts.values()
        ):
            return unavailable("LATEST_SESSION_CHANGE_UNAVAILABLE", n)
        if current is None:
            return unavailable("INSUFFICIENT_PAIRED_VARIATION_OR_COVERAGE", n)
        return {
            **base, "status": "READY", "reason_code": None,
            "normalized_value": spec.direction * max(-1.0, min(1.0, current / spec.scale)),
            "raw_transformed_value": current, "observation_count": n,
            "age_seconds": (self.as_of - latest).total_seconds(),
        }
