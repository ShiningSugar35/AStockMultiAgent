"""Reconstruct D1 unit values from the registered account and unadjusted marks."""
from __future__ import annotations

import json
from collections import defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, time
from decimal import Decimal, localcontext
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.experiments.validation import Policy
from astock.external_accounts import ExternalAccountRepository
from astock.investor_orchestration.regime_reference_views import CanonicalRegimeReferenceViews
from astock.market_data.official_actions import OfficialActionReview
from astock.market_data.official_calendar import (
    latest_expected_daily_close,
    load_official_trading_calendar,
)
from astock.portfolio.regime_budget import AccountDrawdown
from astock.schemas.external_accounts import (
    ExternalAccountEvent,
    ExternalAccountEventType,
    ExternalAccountImportPreview,
    external_import_batch_id,
)
from astock.schemas.market import Market
from astock.schemas.portfolio import PortfolioAnalysisReport
from astock.schemas.reference_data import DailyBarObservation, ReferenceDatasetKind

if TYPE_CHECKING:
    from astock.portfolio.implementation import _Account

SHANGHAI = ZoneInfo("Asia/Shanghai")
FLOW_TYPES = {ExternalAccountEventType.CASH_DEPOSIT, ExternalAccountEventType.CASH_WITHDRAWAL}


class _CoverageGap(Exception):
    """Economic facts are incomplete. The other budget components remain applicable."""


def _event_sources(
    state: StateStore, objects: ObjectStore, events: list[ExternalAccountEvent],
    decision_at: datetime,
) -> set[str]:
    hashes: set[str] = set()
    imported: dict[str, dict[str, ExternalAccountEvent]] = {}
    for event in events:
        if event.created_at > decision_at or event.occurred_at_precision != "EXACT":
            raise _CoverageGap("EVENT_TIME_UNVERIFIED")
        key = f"ExternalAccountEvent:{event.event_id}"
        row = state.artifact_record(key)
        raw = event.source_artifact_hash
        if row and datetime.fromisoformat(str(row["created_at"])) <= decision_at:
            digest = str(row["object_hash"])
            stored = ExternalAccountEvent.model_validate_json(objects.get_bytes(digest))
            if (row["type"] != "ExternalAccountEvent" or stored != event
                    or row["schema_version"] != event.schema_version):
                raise ValueError("registered account event differs from the ledger")
            hashes.add(digest)
        elif raw:
            if raw not in imported:
                with closing(state.connect()) as connection:
                    batch = connection.execute(
                        "SELECT * FROM external_account_import_batch WHERE source_object_hash=? "
                        "AND status='IMPORTED' AND julianday(imported_at)<=julianday(?)",
                        (raw, decision_at.isoformat()),
                    ).fetchall()
                if len(batch) != 1:
                    raise _CoverageGap("EVENT_ORIGINAL_UNAVAILABLE")
                record = batch[0]
                preview = ExternalAccountImportPreview.model_validate_json(record["preview_json"])
                normalized = str(record["normalized_object_hash"])
                if objects.path_for(normalized).stat().st_size > Policy().max_artifact_bytes:
                    raise _CoverageGap("EVENT_REPLAY_BUDGET_EXCEEDED")
                items = [ExternalAccountEvent.model_validate(item)
                         for item in json.loads(objects.get_bytes(normalized))]
                if (preview.source_object_hash != raw
                        or preview.normalized_object_hash != normalized
                        or preview.batch_id != record["batch_id"] or preview.batch_id
                        != external_import_batch_id(source_format=preview.source_format,
                                                    source_object_hash=raw,
                                                    normalized_object_hash=normalized, events=items)
                        or preview.event_ids != sorted(item.event_id for item in items)):
                    raise ValueError("registered import no longer binds the canonical event batch")
                imported[raw] = {item.event_id: item for item in items}
                hashes.add(normalized)
            if imported[raw].get(event.event_id) != event:
                raise ValueError("canonical account event differs from its imported original")
        else:
            raise _CoverageGap("EVENT_ORIGINAL_UNAVAILABLE")
        if raw and raw not in hashes:
            if not objects.verify(raw):
                raise ValueError("account event source object fails verification")
            hashes.add(raw)
    return hashes


class _Marks:
    def __init__(
        self, state: StateStore, objects: ObjectStore, report: PortfolioAnalysisReport,
        decision_at: datetime, hashes: set[str],
    ):
        self.state = state
        self.views = CanonicalRegimeReferenceViews(state, objects)
        self.at = decision_at
        self.hashes = hashes
        self.assets = {f"{asset.market.value}:{asset.company_id}": asset for asset in report.assets}
        if len(self.assets) != len(report.assets):
            raise ValueError("duplicate account valuation security in the analysis")
        self.bars: dict[str, dict[datetime, DailyBarObservation]] = {}
        self.remaining_bars = Policy().max_bars
        self.actions: dict[str, tuple[date, date, set[date]]] = {}

    def _visible(self, release: dict) -> bool:
        registered = self.state.artifact_record(str(release["manifest_artifact_id"]))
        return bool(registered and datetime.fromisoformat(str(registered["created_at"])) <= self.at
                    and datetime.fromisoformat(str(release["available_to_system_at"])) <= self.at)

    def _visible_release_id(self, kind: ReferenceDatasetKind, key: str) -> str | None:
        # Registration uses UTC. Release availability can retain the provider's offset.
        # Keep full microseconds: SQLite julianday() rounds close registration times.
        cutoff = self.at.astimezone(UTC).isoformat(timespec="microseconds")
        with closing(self.state.connect()) as connection:
            connection.create_function(
                "utc_instant", 1,
                lambda value: datetime.fromisoformat(value).astimezone(UTC)
                .isoformat(timespec="microseconds"), deterministic=True,
            )
            selected = connection.execute(
                "SELECT r.release_id FROM market_reference_release r JOIN artifact_registry a "
                "ON a.artifact_id=r.manifest_artifact_id WHERE r.dataset_kind=? AND r.scope_key=? "
                "AND utc_instant(a.created_at)<=? AND utc_instant(r.available_to_system_at)<=? "
                "ORDER BY utc_instant(r.available_to_system_at) DESC,r.release_id DESC LIMIT 1",
                (kind.value, key, cutoff, cutoff),
            ).fetchone()
        return str(selected[0]) if selected else None

    def close(self, key: str, instant: datetime) -> Decimal:
        if key not in self.bars:
            asset = self.assets.get(key)
            if asset is None:
                release_id = self._visible_release_id(ReferenceDatasetKind.DAILY_UNADJUSTED, key)
                if release_id is None:
                    raise _CoverageGap("HISTORICAL_SECURITY_MARK_UNAVAILABLE")
            else:
                release_id = asset.daily_release_id
            release = self.views._release_row(release_id)
            if not self._visible(release):
                raise _CoverageGap("PRICE_RELEASE_NOT_VISIBLE")
            self.remaining_bars -= int(json.loads(release["coverage_json"])["record_count"])
            if self.remaining_bars < 0:
                raise _CoverageGap("PRICE_REPLAY_BUDGET_EXCEEDED")
            if release["coverage_status"] != "COMPLETE":
                raise _CoverageGap("PRICE_RELEASE_INCOMPLETE")
            _, manifest, bars = self.views._daily_rows(release_id)
            if manifest.scope_key != key or (
                asset and asset.daily_release_object_hash != release["manifest_object_hash"]
            ):
                raise ValueError("account price release belongs to another security or version")
            by_close = {bar.session_close_at: bar for bar in bars.values()}
            if len(by_close) != len(bars):
                raise ValueError("duplicate D1 mark for an account security")
            self.hashes.add(str(release["manifest_object_hash"]))
            self.bars[key] = by_close
        bar = self.bars[key].get(instant)
        if bar is None or bar.available_to_system_at > self.at:
            raise _CoverageGap("EXACT_ACCOUNT_MARK_UNAVAILABLE")
        return bar.close

    def verify_overnight_actions(self, key: str, session: date) -> None:
        if key not in self.actions:
            release_id = self._visible_release_id(ReferenceDatasetKind.CORPORATE_ACTION, key)
            if release_id is None:
                raise _CoverageGap("CORPORATE_ACTION_COVERAGE_UNAVAILABLE")
            row = self.views._release_row(release_id)
            manifest = self.views.reference._verified_manifest(row)
            coverage = manifest.coverage
            if (manifest.scope_key != key
                    or manifest.dataset_kind is not ReferenceDatasetKind.CORPORATE_ACTION):
                raise ValueError("account corporate-action evidence has a different security")
            if (coverage.status.value != "COMPLETE"
                    or not coverage.official_action_review_snapshot_id
                    or coverage.requested_start is None or coverage.requested_end is None):
                raise _CoverageGap("CORPORATE_ACTION_COVERAGE_UNAVAILABLE")
            # ACTUAL has no typed dividend entitlement, payment or split event to reconcile.
            # Never interpret the ex-date change alone as account performance.
            ex_dates: set[date] = set()
            if coverage.record_count:
                original = self.state.get_snapshot(coverage.official_action_review_snapshot_id)
                if original is None or original.available_to_system_at > self.at:
                    raise _CoverageGap("CORPORATE_ACTION_COVERAGE_UNAVAILABLE")
                raw = self.views.objects.get_bytes(original.object_sha256)
                review = OfficialActionReview.model_validate(json.loads(raw)["review"])
                ex_dates = {action.ex_date for action in review.actions}
            self.actions[key] = (coverage.requested_start, coverage.requested_end, ex_dates)
            self.hashes.add(str(row["manifest_object_hash"]))
        start, end, ex_dates = self.actions[key]
        if not start <= session <= end:
            raise _CoverageGap("CORPORATE_ACTION_COVERAGE_UNAVAILABLE")
        if session in ex_dates:
            raise _CoverageGap("CORPORATE_ACTION_ACCOUNT_RECONCILIATION_REQUIRED")

    def value(self, cash: Decimal, quantities: dict[str, int], at: datetime) -> Decimal:
        equity = sum((qty * self.close(key, at) for key, qty in quantities.items()), Decimal(0))
        return cash + equity


def _marked_unit(anchor_unit: Decimal, anchor_nav: Decimal, nav: Decimal) -> Decimal:
    """Revalue a unit using the account NAV immediately after its last external flow."""
    return anchor_unit if nav == anchor_nav else anchor_unit * nav / anchor_nav


def _actual_drawdown(
    state: StateStore, objects: ObjectStore, *, account_id: str, account: _Account,
    report: PortfolioAnalysisReport, decision_at: datetime, account_at: datetime,
    frozen_nav: Decimal, project_root: Path,
) -> tuple[AccountDrawdown, set[str]]:
    policy = Policy()
    with closing(state.connect()) as db:
        count = db.execute(
            "SELECT COUNT(*) FROM external_account_event WHERE account_id=? "
            "AND julianday(available_to_system_at)<=julianday(?)",
            (account_id, decision_at.isoformat()),
        ).fetchone()[0]
    if count > policy.max_bars:
        raise _CoverageGap("EVENT_REPLAY_BUDGET_EXCEEDED")
    repository = ExternalAccountRepository(state, objects)
    identity = repository.get_account(account_id)
    events = repository.list_events(account_id, as_of=decision_at)
    if not events or any(event.available_to_system_at > account_at for event in events):
        raise _CoverageGap("ACCOUNT_HISTORY_NOT_BOUND_AT_REQUEST")
    events.sort(key=lambda event: (event.occurred_at, event.sequence_no or 0))
    if (identity is None or identity.created_at > events[0].occurred_at
            or events[0].event_type is not ExternalAccountEventType.CASH_DEPOSIT):
        raise _CoverageGap("CASH_FUNDED_ORIGIN_REQUIRED")
    previous = None
    by_day: dict[date, list[ExternalAccountEvent]] = defaultdict(list)
    for event in events:
        order = event.occurred_at, event.sequence_no
        if order == previous:
            raise _CoverageGap("SIMULTANEOUS_EVENT_ORDER_UNVERIFIED")
        previous = order
        if event.replaces_event_id or event.reverses_event_id:
            raise _CoverageGap("CORRECTED_PERFORMANCE_HISTORY_UNVERIFIED")
        if (event.event_type not in FLOW_TYPES
                and event.event_type is not ExternalAccountEventType.TRADE):
            raise _CoverageGap("NON_TRADE_MOVEMENT_UNCLASSIFIED")
        if event.event_type is ExternalAccountEventType.TRADE and (
            event.trade_fee_cny is None and event.net_cash_cny is None
        ):
            raise _CoverageGap("CONFIRMED_CASH_AND_FEES_REQUIRED")
        by_day[event.occurred_at.astimezone(SHANGHAI).date()].append(event)
    hashes = _event_sources(state, objects, events, decision_at)
    marks = _Marks(state, objects, report, decision_at, hashes)
    calendar = load_official_trading_calendar(
        project_root / "configs/official_trading_calendar.yaml",
    )
    last_close = latest_expected_daily_close(calendar, Market.XSHG, decision_at)
    if last_close is None or events[-1].occurred_at > last_close:
        raise _CoverageGap("LATEST_ACCOUNT_SESSION_UNAVAILABLE")
    sessions = calendar.open_dates(Market.XSHG, min(by_day), last_close.date())
    if sessions is None or not sessions:
        raise _CoverageGap("ACCOUNT_SESSION_CALENDAR_UNAVAILABLE")
    markets = {item.market for item in events if item.market is not None}
    if any(calendar.open_dates(market, min(by_day), last_close.date()) != sessions
           for market in markets):
        raise _CoverageGap("ACCOUNT_SESSION_CALENDAR_UNAVAILABLE")
    security_count = len({(item.market, item.symbol) for item in events if item.symbol})
    if len(events) + security_count * (len(events) + len(sessions)) > policy.max_work_units:
        raise _CoverageGap("EVENT_REPLAY_BUDGET_EXCEEDED")
    cash = Decimal(0)
    quantities: dict[str, int] = {}
    session_set = set(sessions)
    anchor_nav = Decimal(0)
    anchor_unit = unit = peak = Decimal(1)
    episode = events[0].occurred_at
    for day in sorted(session_set | by_day.keys()):
        close = datetime.combine(day, time(15), SHANGHAI)
        if day in session_set:
            for key in quantities:
                marks.verify_overnight_actions(key, day)
        for event in by_day.get(day, ()):
            if event.occurred_at > close and quantities:
                raise _CoverageGap("POST_CLOSE_ACCOUNT_MOVEMENT")
            if event.event_type in FLOW_TYPES:
                amount = event.amount_cny
                assert amount is not None
                if event.event_type is ExternalAccountEventType.CASH_WITHDRAWAL:
                    amount = -amount
                if anchor_nav:
                    if quantities and (day not in session_set or event.occurred_at != close):
                        raise _CoverageGap("EXTERNAL_FLOW_REQUIRES_SAME_TIME_MARK")
                    before = marks.value(cash, quantities, event.occurred_at)
                    if before <= 0 or before + amount < 0:
                        raise _CoverageGap("INVALID_PRE_FLOW_NAV")
                    if before + amount == 0 and quantities:
                        raise _CoverageGap("FULL_REDEMPTION_REQUIRES_FLAT_ACCOUNT")
                    # Shares change by flow / pre-flow unit. Carry that unit forward
                    # directly so recurring fractional shares cannot create P&L.
                    anchor_unit = _marked_unit(anchor_unit, anchor_nav, before)
                    anchor_nav = before + amount
                else:
                    if quantities or cash != 0 or amount <= 0:
                        raise _CoverageGap("CASH_FUNDED_ORIGIN_REQUIRED")
                    anchor_nav = amount
                    anchor_unit = peak = Decimal(1)
                    episode = event.occurred_at
                cash += amount
            else:
                if event.occurred_at > close or day not in session_set:
                    raise _CoverageGap("TRADE_OUTSIDE_D1_SESSION")
                assert event.market and event.symbol and event.quantity and event.price_cny
                key = f"{event.market.value}:{event.symbol}"
                sign = 1 if event.side == "BUY" else -1
                net = event.net_cash_cny
                if net is None:
                    assert event.trade_fee_cny is not None
                    net = event.quantity * event.price_cny + sign * event.trade_fee_cny
                cash -= sign * net
                quantity = quantities.get(key, 0) + sign * event.quantity
                if quantity < 0:
                    raise ValueError("negative holding in the confirmed account timeline")
                if quantity:
                    quantities[key] = quantity
                else:
                    quantities.pop(key)
            if cash < 0:
                raise _CoverageGap("UNLEVERED_ACCOUNT_CASH_REQUIRED")
        if anchor_nav and day in session_set:
            value = marks.value(cash, quantities, close)
            if value <= 0:
                raise _CoverageGap("POSITIVE_MARKED_NAV_REQUIRED")
            unit = _marked_unit(anchor_unit, anchor_nav, value)
            peak = max(peak, unit)
    if (not anchor_nav or marks.value(cash, quantities, last_close) != frozen_nav
            or cash != account.cash_cny):
        raise ValueError("unit NAV endpoint differs from frozen account capital")
    expected = {key: pos.quantity for key, pos in account.positions.items() if pos.quantity}
    if quantities != expected:
        raise ValueError("unit NAV endpoint differs from frozen account holdings")
    for key in quantities:
        if marks.close(key, last_close) * 100 != marks.assets[key].latest_close_fen:
            raise ValueError("frozen account price differs from its dated release")
    summary = AccountDrawdown(basis="VERIFIED_D1_UNIT_NAV", episode_start=episode,
                              last_session=last_close.date(), unit_nav=unit, peak_unit_nav=peak)
    return summary, hashes


def derive_account_drawdown(
    state: StateStore, objects: ObjectStore, *, account_id: str, account: _Account,
    report: PortfolioAnalysisReport, decision_at: datetime, account_at: datetime,
    frozen_nav: Decimal, project_root: Path,
) -> tuple[AccountDrawdown, set[str]]:
    if account.lane.value == "PAPER":
        # Existing formal paper marks contain NAV and prices, but no per-mark ledger
        # revision or quantities. They cannot establish a continuous account peak.
        return AccountDrawdown(basis="PAPER_MARK_HISTORY_UNBOUND"), set()
    try:
        with localcontext() as context:
            context.prec = 34
            return _actual_drawdown(state, objects, account_id=account_id, account=account,
                                    report=report, decision_at=decision_at, account_at=account_at,
                                    frozen_nav=frozen_nav, project_root=project_root)
    except _CoverageGap as gap:
        return AccountDrawdown(basis=str(gap)), set()
