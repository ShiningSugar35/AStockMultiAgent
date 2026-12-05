"""Confirmed, immutable operation boundary for the local paper account."""

from __future__ import annotations

import base64
import binascii
import json
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Protocol, TypeVar, cast
from zoneinfo import ZoneInfo

import pyarrow.parquet as pq
import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from pydantic import ValidationError

from astock.core.errors import FailureClass, PolicyError
from astock.core.hashing import canonical_json_bytes, content_hash, sha256_bytes
from astock.core.object_lifecycle import guard_object_references, publication_scope
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.market_data.reference import MarketReferenceService
from astock.paper_trading.etf_policy import ETFExecutionPolicy, ETFInstrumentExecutionRule
from astock.paper_trading.ledger import LedgerService
from astock.schemas import (
    CorporateActionObservation,
    CorporateActionStatus,
    DailyBarObservation,
    DatasetReleaseManifest,
    InstrumentRecord,
    InstrumentType,
    Market,
    PaperCancelOrderPayload,
    PaperMarkPayload,
    PaperOperationReport,
    PaperOperationRequest,
    PaperOperationStatus,
    PaperOrderValidity,
    PaperPlaceOrderPayload,
    PaperRecoverPayload,
    PaperSettlePayload,
    PaperUserConfirmation,
    ReferenceCoverageStatus,
    ReferenceDatasetKind,
    ReplayFeeSchedule,
    TradingSession,
)
from astock.schemas.portfolio_decision import InstrumentTradingUnitRule, SettlementCycle

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_CONFIRMATION_DOMAIN = b"ASTOCK:PAPER_OPERATION_CONFIRMATION:v2\x00"
_RecordT = TypeVar(
    "_RecordT", TradingSession, InstrumentRecord, DailyBarObservation, CorporateActionObservation
)


class PaperReferenceVerifier(Protocol):
    def calendar(
        self, market: Market, release_id: str, *, visible_at: datetime
    ) -> list[TradingSession]: ...

    def instrument(
        self, market: Market, symbol: str, release_id: str, *, visible_at: datetime
    ) -> InstrumentRecord: ...

    def daily(
        self, market: Market, symbol: str, release_id: str, *, visible_at: datetime
    ) -> list[DailyBarObservation]: ...

    def corporate_actions(
        self, market: Market, release_id: str, *, visible_at: datetime
    ) -> list[CorporateActionObservation]: ...

    def trading_classification(
        self,
        instrument: InstrumentRecord,
        *,
        visible_at: datetime,
    ) -> PaperInstrumentTradingFacts: ...


@dataclass(frozen=True, slots=True)
class PaperInstrumentTradingFacts:
    """Explicit PIT classification derived only from frozen reference/rule artifacts."""

    board: str
    risk_status: str
    fixed_price_limit_eligible: bool
    suspension_status_verified: bool
    suspended: bool
    evidence_id: str
    special_regime: str = "ORDINARY"
    price_limit_rate_bps: int | None = None
    rule_version: str | None = None
    instrument_release_id: str | None = None
    calendar_release_id: str | None = None
    daily_release_id: str | None = None


@dataclass(frozen=True, slots=True)
class PaperBoardRule:
    market: Market
    board: str
    symbol_prefixes: tuple[str, ...]
    effective_from: date
    no_fixed_price_limit_first_n_sessions: int
    source_urls: tuple[str, ...]
    minimum_quantity: int | None = None
    quantity_step: int | None = None
    limit_maximum: int | None = None
    market_maximum: int | None = None

    def matches(self, symbol: str, trade_date: date) -> bool:
        return self.effective_from <= trade_date and any(
            symbol.startswith(prefix) for prefix in self.symbol_prefixes
        )


@dataclass(frozen=True, slots=True)
class PaperPriceLimitRule:
    market: Market
    board: str
    risk_status: str
    effective_from: date
    rate_bps: int
    source_urls: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PaperTradingRuleBook:
    rule_version: str
    effective_from: date
    price_limit_rules: tuple[PaperPriceLimitRule, ...]
    board_rules: tuple[PaperBoardRule, ...] = ()

    def stock_unit(
        self, market: Market, symbol: str, as_of: datetime, *, market_order: bool = False,
    ) -> InstrumentTradingUnitRule:
        board = self.board_rule(
            market=market, symbol=symbol, trade_date=as_of.astimezone(_SHANGHAI).date(),
        )
        maximum = board.market_maximum if market_order else board.limit_maximum
        if board.minimum_quantity is None or board.quantity_step is None or maximum is None:
            raise _needs_info("Board classification lacks explicit declaration quantities")
        return InstrumentTradingUnitRule(
            schema_version="stock-declaration-unit-v2", instrument_id=f"{market.value}:{symbol}",
            instrument_type=InstrumentType.STOCK, board=board.board,
            order_method="MARKET" if market_order else "LIMIT",
            minimum_buy_quantity=board.minimum_quantity,
            minimum_sell_quantity=board.minimum_quantity,
            buy_lot_size=board.quantity_step, sell_lot_size=board.quantity_step,
            maximum_order_quantity=maximum,
            allow_odd_lot_with_whole_lots=board.quantity_step > 1,
            tick_size_cny=Decimal("0.01"), settlement_cycle=SettlementCycle.T1,
            effective_from=board.effective_from, source_urls=sorted(board.source_urls),
            created_at=as_of,
        )

    def board_rule(
        self,
        *,
        market: Market,
        symbol: str,
        trade_date: date,
    ) -> PaperBoardRule:
        matches = [
            rule
            for rule in self.board_rules
            if rule.market is market and rule.matches(symbol, trade_date)
        ]
        if len(matches) != 1:
            raise _needs_info("No exact effective-dated board-code rule is frozen")
        return matches[0]

    def price_limit_bps(
        self,
        *,
        market: Market,
        board: str,
        risk_status: str,
        trade_date: date,
    ) -> int:
        matches = [
            rule
            for rule in self.price_limit_rules
            if rule.market is market
            and rule.board == board
            and rule.risk_status == risk_status
            and rule.effective_from <= trade_date
        ]
        if len(matches) != 1 or trade_date < self.effective_from:
            raise _needs_info("No exact effective-dated price-limit rule is frozen")
        return matches[0].rate_bps


def load_paper_trading_rules(path: Path) -> PaperTradingRuleBook:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("price_limit_rules"), list):
        raise ValueError("Paper trading rules must contain price_limit_rules")
    rules: list[PaperPriceLimitRule] = []
    for value in raw["price_limit_rules"]:
        if not isinstance(value, dict):
            raise ValueError("Invalid paper price-limit rule")
        rules.append(
            PaperPriceLimitRule(
                market=Market(str(value["market"])),
                board=str(value["board"]),
                risk_status=str(value["risk_status"]),
                effective_from=datetime.fromisoformat(str(value["effective_from"])).date(),
                rate_bps=int(value["rate_bps"]),
                source_urls=tuple(str(item) for item in value.get("source_urls", [])),
            )
        )
    board_rules: list[PaperBoardRule] = []
    for value in raw.get("board_rules", []):
        if not isinstance(value, dict):
            raise ValueError("Invalid paper board rule")
        prefixes = tuple(str(item) for item in value.get("symbol_prefixes", []))
        if not prefixes or len(prefixes) != len(set(prefixes)):
            raise ValueError("Paper board rule prefixes must be non-empty and unique")
        first_n = int(value.get("no_fixed_price_limit_first_n_sessions", 0))
        if first_n < 0:
            raise ValueError("Paper board special-session count cannot be negative")
        board_rules.append(
            PaperBoardRule(
                market=Market(str(value["market"])),
                board=str(value["board"]),
                symbol_prefixes=prefixes,
                effective_from=datetime.fromisoformat(str(value["effective_from"])).date(),
                no_fixed_price_limit_first_n_sessions=first_n,
                minimum_quantity=int(value["minimum_quantity"]),
                quantity_step=int(value["quantity_step"]),
                limit_maximum=int(value["limit_maximum"]),
                market_maximum=int(value["market_maximum"]),
                source_urls=tuple(str(item) for item in value.get("source_urls", [])),
            )
        )
    return PaperTradingRuleBook(
        rule_version=str(raw["rule_version"]),
        effective_from=datetime.fromisoformat(str(raw["effective_from"])).date(),
        price_limit_rules=tuple(rules),
        board_rules=tuple(board_rules),
    )


def load_paper_authorization_keys(path: Path) -> dict[str, str]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Paper trading rules must be a YAML object")
    values = raw.get("authorization_keys", [])
    if not isinstance(values, list):
        raise ValueError("authorization_keys must be a list")
    result: dict[str, str] = {}
    for value in values:
        if (
            not isinstance(value, dict)
            or not value.get("key_id")
            or not value.get("public_key_pem")
        ):
            raise ValueError("Invalid paper authorization key")
        key_id = str(value["key_id"])
        if key_id in result:
            raise ValueError("Duplicate paper authorization key id")
        result[key_id] = str(value["public_key_pem"])
    return result


class MarketReferencePaperVerifier:
    """Read only PIT reference releases and derive versioned trading facts."""

    def __init__(
        self,
        reference: MarketReferenceService,
        trading_rules: PaperTradingRuleBook | None = None,
    ) -> None:
        self.reference = reference
        self.trading_rules = trading_rules

    def calendar(
        self, market: Market, release_id: str, *, visible_at: datetime
    ) -> list[TradingSession]:
        records = self._records(
            ReferenceDatasetKind.TRADING_CALENDAR,
            market.value,
            release_id,
            visible_at,
            TradingSession,
        )
        if any(item.exchange is not market for item in records):
            raise _needs_info("Calendar release contains a mismatched exchange identity")
        return records

    def instrument(
        self, market: Market, symbol: str, release_id: str, *, visible_at: datetime
    ) -> InstrumentRecord:
        records: list[InstrumentRecord] = []
        for scope in (market.value, "ALL"):
            try:
                records = self._records(
                    ReferenceDatasetKind.INSTRUMENT_MASTER,
                    scope,
                    release_id,
                    visible_at,
                    InstrumentRecord,
                )
                break
            except PolicyError:
                continue
        matches = [item for item in records if item.market is market and item.symbol == symbol]
        if len(matches) != 1:
            raise _needs_info("Instrument release does not prove one tradable symbol")
        return matches[0]

    def resolve_instrument(
        self,
        symbol: str,
        *,
        visible_at: datetime,
    ) -> tuple[InstrumentRecord, str]:
        matches: list[tuple[InstrumentRecord, str]] = []
        for scope in ("ALL", Market.XSHG.value, Market.XSHE.value, Market.BJSE.value):
            try:
                manifest = self._visible_manifest(
                    ReferenceDatasetKind.INSTRUMENT_MASTER,
                    scope,
                    visible_at=visible_at,
                )
                records = self._records(
                    ReferenceDatasetKind.INSTRUMENT_MASTER,
                    scope,
                    manifest.release_id,
                    visible_at,
                    InstrumentRecord,
                )
            except PolicyError:
                continue
            matches.extend(
                (item, manifest.release_id)
                for item in records
                if item.symbol == symbol and item.tradable
            )
        unique = {
            (item.instrument_id, release_id): (item, release_id) for item, release_id in matches
        }
        identities = {item.instrument_id for item, _ in unique.values()}
        if len(identities) != 1:
            raise _needs_info("Visible instrument master does not prove one tradable identity")
        chosen = sorted(unique.values(), key=lambda item: item[1])[-1]
        return chosen

    def daily(
        self, market: Market, symbol: str, release_id: str, *, visible_at: datetime
    ) -> list[DailyBarObservation]:
        records = self._records(
            ReferenceDatasetKind.DAILY_UNADJUSTED,
            f"{market.value}:{symbol}",
            release_id,
            visible_at,
            DailyBarObservation,
        )
        instrument_id = f"{market.value}:{symbol}"
        if any(
            item.market is not market
            or item.symbol != symbol
            or item.instrument_id != instrument_id
            for item in records
        ):
            raise _needs_info("Daily release contains a mismatched instrument identity")
        return records

    def visible_daily_history(
        self,
        market: Market,
        symbol: str,
        *,
        visible_at: datetime,
    ) -> tuple[list[DailyBarObservation], str]:
        """Load the latest immutable daily release for the requested operational time."""

        scope = f"{market.value}:{symbol}"
        manifest = self._visible_manifest(
            ReferenceDatasetKind.DAILY_UNADJUSTED,
            scope,
            visible_at=visible_at,
        )
        records = self._records(
            ReferenceDatasetKind.DAILY_UNADJUSTED,
            scope,
            manifest.release_id,
            visible_at,
            DailyBarObservation,
        )
        instrument_id = f"{market.value}:{symbol}"
        if any(
            item.market is not market
            or item.symbol != symbol
            or item.instrument_id != instrument_id
            for item in records
        ):
            raise _needs_info("Visible daily release contains a mismatched instrument identity")
        return records, manifest.release_id

    def corporate_actions(
        self, market: Market, release_id: str, *, visible_at: datetime
    ) -> list[CorporateActionObservation]:
        rows = self.reference.state.list_market_reference_releases(
            ReferenceDatasetKind.CORPORATE_ACTION.value
        )
        match = next(
            (
                row
                for row in rows
                if row["release_id"] == release_id
                and str(row["scope_key"]).startswith(f"{market.value}:")
            ),
            None,
        )
        if match is None:
            raise _needs_info("Corporate-action release is not registered for the market")
        return self._records(
            ReferenceDatasetKind.CORPORATE_ACTION,
            str(match["scope_key"]),
            release_id,
            visible_at,
            CorporateActionObservation,
        )

    def trading_classification(
        self,
        instrument: InstrumentRecord,
        *,
        visible_at: datetime,
    ) -> PaperInstrumentTradingFacts:
        if self.trading_rules is None:
            raise _needs_info("Versioned paper trading rules are not configured")
        local = visible_at.astimezone(_SHANGHAI)
        trade_date = local.date()
        if instrument.available_to_system_at > visible_at or instrument.status_date > trade_date:
            raise _needs_info("Instrument classification contains future-visible status")
        if instrument.listing_date is None:
            raise _needs_info(
                "Instrument listing date is required for special-regime classification"
            )
        if instrument.listing_date > trade_date:
            raise _needs_info("Instrument is not yet listed at the requested as_of")
        if instrument.delisting_date is not None and instrument.delisting_date <= trade_date:
            raise _needs_info(
                "Delisted/delisting instrument requires a dedicated special-regime source"
            )

        instrument_manifest = self._instrument_manifest(instrument, visible_at=visible_at)
        board_rule = self.trading_rules.board_rule(
            market=instrument.market,
            symbol=instrument.symbol,
            trade_date=trade_date,
        )
        calendar_manifest = self._visible_manifest(
            ReferenceDatasetKind.TRADING_CALENDAR,
            instrument.market.value,
            visible_at=visible_at,
        )
        sessions = self._records(
            ReferenceDatasetKind.TRADING_CALENDAR,
            instrument.market.value,
            calendar_manifest.release_id,
            visible_at,
            TradingSession,
        )
        open_dates = sorted(item.session_date for item in sessions if item.is_open)
        completed_open_dates = [item for item in open_dates if item <= trade_date]
        if not completed_open_dates:
            raise _needs_info("No point-in-time visible open session exists for classification")
        target_session = completed_open_dates[-1]
        if target_session == trade_date and local.time() < time(15, 0):
            raise _needs_info(
                "Current-session suspension cannot be verified before the session close"
            )

        daily_manifest = self._visible_manifest(
            ReferenceDatasetKind.DAILY_UNADJUSTED,
            f"{instrument.market.value}:{instrument.symbol}",
            visible_at=visible_at,
        )
        daily = self._records(
            ReferenceDatasetKind.DAILY_UNADJUSTED,
            f"{instrument.market.value}:{instrument.symbol}",
            daily_manifest.release_id,
            visible_at,
            DailyBarObservation,
        )
        target_rows = [item for item in daily if item.session_date == target_session]
        if len(target_rows) != 1:
            raise _needs_info(
                "Latest open session lacks one exact daily record; suspension is not inferable"
            )
        target_bar = target_rows[0]
        suspended = target_bar.volume == 0

        special_regime = "ORDINARY"
        fixed_limit = True
        rate_bps: int | None = None
        listing_age_days = (target_session - instrument.listing_date).days
        if listing_age_days <= 45:
            if instrument.listing_date not in open_dates:
                raise _needs_info(
                    "Calendar coverage does not include the listing date needed for IPO regime"
                )
            sessions_since_listing = [
                item for item in open_dates if instrument.listing_date <= item <= target_session
            ]
            if len(sessions_since_listing) <= board_rule.no_fixed_price_limit_first_n_sessions:
                special_regime = "IPO_INITIAL_NO_FIXED_PRICE_LIMIT"
                fixed_limit = False
        if suspended:
            special_regime = "SUSPENDED"
            fixed_limit = False
        if fixed_limit:
            rate_bps = self.trading_rules.price_limit_bps(
                market=instrument.market,
                board=board_rule.board,
                risk_status="RISK_WARNING" if instrument.is_st else "NORMAL",
                trade_date=target_session,
            )

        # A mature ordinary classification must prove recent continuity so a first-day
        # relisting/special-session condition cannot be silently inferred away.
        recent_open_dates = [item for item in open_dates if item <= target_session][-5:]
        observed_dates = {item.session_date for item in daily}
        if special_regime == "ORDINARY" and (
            len(recent_open_dates) < 5
            or any(item not in observed_dates for item in recent_open_dates)
        ):
            raise _needs_info(
                "Recent daily continuity is insufficient to exclude a special trading regime"
            )

        evidence_id = content_hash(
            {
                "rule_version": self.trading_rules.rule_version,
                "instrument_snapshot_id": instrument.source_snapshot_id,
                "instrument_release_id": instrument_manifest.release_id,
                "calendar_release_id": calendar_manifest.release_id,
                "daily_release_id": daily_manifest.release_id,
                "target_session": target_session.isoformat(),
                "board": board_rule.board,
                "risk_status": "RISK_WARNING" if instrument.is_st else "NORMAL",
                "special_regime": special_regime,
                "suspended": suspended,
            }
        )
        return PaperInstrumentTradingFacts(
            board=board_rule.board,
            risk_status="RISK_WARNING" if instrument.is_st else "NORMAL",
            fixed_price_limit_eligible=fixed_limit,
            suspension_status_verified=True,
            suspended=suspended,
            evidence_id=evidence_id,
            special_regime=special_regime,
            price_limit_rate_bps=rate_bps,
            rule_version=self.trading_rules.rule_version,
            instrument_release_id=instrument_manifest.release_id,
            calendar_release_id=calendar_manifest.release_id,
            daily_release_id=daily_manifest.release_id,
        )

    def _instrument_manifest(
        self,
        instrument: InstrumentRecord,
        *,
        visible_at: datetime,
    ) -> DatasetReleaseManifest:
        for scope in (instrument.market.value, "ALL"):
            try:
                manifest = self._visible_manifest(
                    ReferenceDatasetKind.INSTRUMENT_MASTER,
                    scope,
                    visible_at=visible_at,
                )
                records = self._records(
                    ReferenceDatasetKind.INSTRUMENT_MASTER,
                    scope,
                    manifest.release_id,
                    visible_at,
                    InstrumentRecord,
                )
            except PolicyError:
                continue
            if any(item == instrument for item in records):
                return manifest
        raise _needs_info("Instrument is not bound to one current complete reference release")

    def _visible_manifest(
        self,
        kind: ReferenceDatasetKind,
        scope: str,
        *,
        visible_at: datetime,
    ) -> DatasetReleaseManifest:
        _ = visible_at  # compatibility only; current research ignores historical cutoff
        status = self.reference.status(kind, scope)
        if status.get("status") != "AVAILABLE":
            raise _needs_info(f"Verified {kind.value} release is unavailable")
        try:
            manifest = DatasetReleaseManifest.model_validate(status["release"])
        except (KeyError, ValidationError) as exc:
            raise _needs_info("Reference release manifest is invalid") from exc
        if manifest.coverage.status is not ReferenceCoverageStatus.COMPLETE:
            raise _needs_info("Reference release coverage is not COMPLETE")
        return manifest

    def _records(
        self,
        kind: ReferenceDatasetKind,
        scope: str,
        release_id: str,
        visible_at: datetime,
        model: type[_RecordT],
    ) -> list[_RecordT]:
        manifest = self._visible_manifest(
            kind,
            scope,
            visible_at=visible_at,
        )
        if manifest.release_id != release_id:
            raise _needs_info("Requested release is not the current reference head")
        records: list[_RecordT] = []
        for descriptor in manifest.canonical_files:
            path = (self.reference.parquet.root / descriptor.path).resolve()
            if not path.is_relative_to(self.reference.parquet.root):
                raise _policy("Reference descriptor escapes the Parquet root")
            try:
                if sha256_bytes(path.read_bytes()) != descriptor.sha256:
                    raise _needs_info("Verified reference Parquet content hash changed")
                values = pq.read_table(path, columns=["record_json"]).column(0).to_pylist()
                records.extend(model.model_validate(json.loads(value)) for value in values)
            except (OSError, TypeError, ValueError, ValidationError) as exc:
                raise _needs_info("Verified reference records cannot be decoded") from exc
        if len(records) != manifest.coverage.record_count:
            raise _needs_info("Verified reference row count changed")
        return records


class PaperOperationService:
    def __init__(
        self,
        state: StateStore,
        objects: ObjectStore,
        ledger: LedgerService,
        references: PaperReferenceVerifier,
        fee_schedule: ReplayFeeSchedule,
        *,
        clock: Callable[[], datetime] | None = None,
        trusted_confirmation_keys: Mapping[str, str | bytes] | None = None,
        trading_rules: PaperTradingRuleBook | None = None,
        etf_execution_policy: ETFExecutionPolicy | None = None,
    ) -> None:
        self.state = state
        self.objects = objects.bind_state(state)
        self.ledger = ledger
        self.references = references
        self.fee_schedule = fee_schedule
        self.clock = clock or (lambda: datetime.now(UTC))
        self.trusted_confirmation_keys = dict(trusted_confirmation_keys or {})
        self.trading_rules = trading_rules or PaperTradingRuleBook(
            rule_version="UNCONFIGURED",
            effective_from=date.max,
            price_limit_rules=(),
        )
        self.etf_execution_policy = etf_execution_policy

    @publication_scope()
    def execute(
        self,
        request: PaperOperationRequest,
        confirmation: PaperUserConfirmation | None,
        *,
        expected_operation_type: str | None = None,
    ) -> PaperOperationReport:
        request_hash = paper_request_hash(request)
        if request.operation_id != request_hash:
            raise _policy("Operation id does not match the immutable request hash")
        if expected_operation_type and request.payload.operation_type != expected_operation_type:
            raise _policy("Operation payload does not match the CLI command")

        # A terminal result is immutable and recoverable even after the original
        # authorization window has elapsed.  Never re-authorize completed work.
        previous = self._completed_report(request.operation_id)
        if previous is not None:
            if previous.request_hash != request_hash:
                raise _policy("Completed operation request hash collision")
            return previous
        committed = self._committed_result(request.operation_id)
        if committed is not None:
            return self._finish_committed(request, request_hash, committed)

        authorization_key = self._validate_confirmation(
            request,
            confirmation,
            request_hash,
        )
        assert confirmation is not None
        request_bytes = paper_request_bytes(request)
        confirmation_bytes = paper_confirmation_bytes(confirmation)
        request_ref = self.objects.put_bytes(request_bytes)
        confirmation_ref = self.objects.put_bytes(confirmation_bytes)
        authorization_key_ref = self.objects.put_bytes(authorization_key)
        self._register(
            request,
            confirmation,
            request_hash,
            request_ref.sha256,
            confirmation_ref.sha256,
            authorization_key_ref.sha256,
        )
        previous = self._completed_report(request.operation_id)
        if previous is not None:
            return previous

        try:
            with self.ledger.atomic():
                raced = self._completed_report(request.operation_id)
                if raced is not None:
                    report = raced
                else:
                    result = self._dispatch(request)
                    self._commit_result(request.operation_id, result)
                    if (
                        isinstance(request.payload, PaperRecoverPayload)
                        and result.get("status") == "RECOVERED"
                    ):
                        with self.ledger.transaction() as connection:
                            self._transition(
                                connection,
                                request.operation_id,
                                PaperOperationStatus.RECOVERED,
                                self.clock().astimezone(UTC).isoformat(),
                                reason_code="DAY_ORDER_EXPIRY_APPLIED",
                            )
                    completed_at = self.clock().astimezone(UTC)
                    report = PaperOperationReport(
                        created_at=completed_at,
                        operation_id=request.operation_id,
                        operation_type=request.payload.operation_type,
                        account_id=request.account_id,
                        status=PaperOperationStatus.COMPLETE,
                        request_hash=request_hash,
                        confirmation_id=confirmation.confirmation_id,
                        result=result,
                        completed_at=completed_at,
                    )
                    self._complete(report)
        except PolicyError as exc:
            status = (
                PaperOperationStatus.NEEDS_INFO
                if exc.failure_class is FailureClass.DATA_QUALITY
                else PaperOperationStatus.REJECTED
            )
            self._fail(request.operation_id, status, reason_code=exc.failure_class.value)
            raise
        except Exception:
            self._fail(
                request.operation_id,
                PaperOperationStatus.INTERRUPTED,
                reason_code="UNEXPECTED_EXCEPTION",
            )
            raise
        self._after_commit(report)
        return report

    def _validate_confirmation(
        self,
        request: PaperOperationRequest,
        confirmation: PaperUserConfirmation | None,
        request_hash: str,
    ) -> bytes:
        if confirmation is None:
            raise _policy("A signed independent user confirmation is required")
        if confirmation.schema_version != "paper-user-confirmation-v2":
            raise _policy("Unsupported paper confirmation schema version")
        if confirmation.confirmation_id != paper_confirmation_hash(confirmation):
            raise _policy("Confirmation id does not match its immutable payload")
        if (
            confirmation.operation_id != request.operation_id
            or confirmation.request_hash != request_hash
            or confirmation.account_id != request.account_id
            or confirmation.operation_type != request.payload.operation_type
        ):
            raise _policy("Confirmation does not bind the exact request hash")
        key_pem = self.trusted_confirmation_keys.get(confirmation.key_id)
        if key_pem is None:
            raise _policy("Confirmation key is not configured or trusted")
        key_bytes = key_pem.encode("utf-8") if isinstance(key_pem, str) else key_pem
        if not paper_confirmation_signature_valid(confirmation, key_bytes):
            raise _policy("Confirmation signature verification failed")
        if confirmation.confirmed_at < request.requested_at:
            raise _policy("Confirmation predates the request")
        now = self.clock().astimezone(UTC)
        if confirmation.confirmed_at.astimezone(UTC) > now:
            raise _policy("Confirmation timestamp is in the future")
        if now > request.expires_at.astimezone(UTC) or now > confirmation.expires_at.astimezone(
            UTC
        ):
            raise _policy("Operation confirmation has expired")
        return key_bytes

    def _register(
        self,
        request: PaperOperationRequest,
        confirmation: PaperUserConfirmation,
        request_hash: str,
        request_object_hash: str,
        confirmation_object_hash: str,
        authorization_key_object_hash: str,
    ) -> None:
        now = self.clock().astimezone(UTC).isoformat()
        request_json = paper_request_bytes(request).decode()
        confirmation_json = paper_confirmation_bytes(confirmation).decode()
        confirmation_hash = paper_confirmation_hash(confirmation)
        with self.ledger.transaction() as connection:
            guard_object_references(
                connection, required_hashes=[
                    request_object_hash, confirmation_object_hash, authorization_key_object_hash,
                ],
                referenced_values=[request_json, confirmation_json],
            )
            account = connection.execute(
                "SELECT 1 FROM paper_account WHERE account_id=?", (request.account_id,)
            ).fetchone()
            if account is None:
                raise ValueError(f"Unknown paper account: {request.account_id}")
            collision = connection.execute(
                "SELECT operation_id,request_hash FROM paper_operation_request "
                "WHERE account_id=? AND operation_type=? AND idempotency_key=?",
                (request.account_id, request.payload.operation_type, request.idempotency_key),
            ).fetchone()
            if collision is not None and (
                collision["operation_id"] != request.operation_id
                or collision["request_hash"] != request_hash
            ):
                raise _policy("Paper operation idempotency-key collision")
            existing = connection.execute(
                "SELECT request_hash,request_object_hash,payload_json "
                "FROM paper_operation_request WHERE operation_id=?",
                (request.operation_id,),
            ).fetchone()
            expected_request = (request_hash, request_object_hash, request_json)
            if existing is not None and tuple(existing) != expected_request:
                raise _policy("Paper operation identity collision")
            if existing is None:
                connection.execute(
                    "INSERT INTO paper_operation_request(operation_id,account_id,operation_type,"
                    "idempotency_key,request_hash,request_object_hash,requested_at,expires_at,"
                    "payload_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        request.operation_id,
                        request.account_id,
                        request.payload.operation_type,
                        request.idempotency_key,
                        request_hash,
                        request_object_hash,
                        request.requested_at.isoformat(),
                        request.expires_at.isoformat(),
                        request_json,
                        now,
                    ),
                )
                self._transition(
                    connection, request.operation_id, PaperOperationStatus.PLANNED, now
                )
            stored_confirmation = connection.execute(
                "SELECT operation_id,request_hash,confirmation_hash,confirmation_object_hash,"
                "payload_json FROM paper_operation_confirmation WHERE confirmation_id=?",
                (confirmation.confirmation_id,),
            ).fetchone()
            expected_confirmation = (
                request.operation_id,
                request_hash,
                confirmation_hash,
                confirmation_object_hash,
                confirmation_json,
            )
            if (
                stored_confirmation is not None
                and tuple(stored_confirmation) != expected_confirmation
            ):
                raise _policy("Paper confirmation identity collision")
            if stored_confirmation is None:
                connection.execute(
                    "INSERT INTO paper_operation_confirmation(confirmation_id,operation_id,"
                    "request_hash,confirmed_at,expires_at,confirmation_hash,"
                    "confirmation_object_hash,key_id,nonce,signature_algorithm,payload_json,"
                    "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        confirmation.confirmation_id,
                        request.operation_id,
                        request_hash,
                        confirmation.confirmed_at.isoformat(),
                        confirmation.expires_at.isoformat(),
                        confirmation_hash,
                        confirmation_object_hash,
                        confirmation.key_id,
                        confirmation.nonce,
                        confirmation.signature_algorithm,
                        confirmation_json,
                        now,
                    ),
                )
            key_binding = connection.execute(
                "SELECT key_id,public_key_object_hash FROM "
                "paper_confirmation_key_binding WHERE confirmation_id=?",
                (confirmation.confirmation_id,),
            ).fetchone()
            expected_key_binding = (
                confirmation.key_id,
                authorization_key_object_hash,
            )
            if key_binding is not None and tuple(key_binding) != expected_key_binding:
                raise _policy("Paper confirmation authorization-key collision")
            if key_binding is None:
                connection.execute(
                    "INSERT INTO paper_confirmation_key_binding("
                    "confirmation_id,key_id,public_key_object_hash,created_at"
                    ") VALUES(?,?,?,?)",
                    (
                        confirmation.confirmation_id,
                        confirmation.key_id,
                        authorization_key_object_hash,
                        now,
                    ),
                )
            nonce = connection.execute(
                "SELECT operation_id,confirmation_id FROM paper_confirmation_nonce "
                "WHERE key_id=? AND nonce=?",
                (confirmation.key_id, confirmation.nonce),
            ).fetchone()
            if nonce is not None and tuple(nonce) != (
                request.operation_id,
                confirmation.confirmation_id,
            ):
                raise _policy("Confirmation nonce has already been consumed")
            if nonce is None:
                connection.execute(
                    "INSERT INTO paper_confirmation_nonce(key_id,nonce,operation_id,"
                    "confirmation_id,consumed_at) VALUES(?,?,?,?,?)",
                    (
                        confirmation.key_id,
                        confirmation.nonce,
                        request.operation_id,
                        confirmation.confirmation_id,
                        now,
                    ),
                )
            execution = connection.execute(
                "SELECT status FROM paper_operation_execution WHERE operation_id=?",
                (request.operation_id,),
            ).fetchone()
            if execution is None:
                connection.execute(
                    "INSERT INTO paper_operation_execution(operation_id,status,attempt_count) "
                    "VALUES(?,?,1)",
                    (request.operation_id, PaperOperationStatus.VALIDATED.value),
                )
                self._transition(
                    connection, request.operation_id, PaperOperationStatus.VALIDATED, now
                )
            elif execution["status"] not in {
                PaperOperationStatus.COMMITTED.value,
                PaperOperationStatus.COMPLETE.value,
            }:
                connection.execute(
                    "UPDATE paper_operation_execution SET attempt_count=attempt_count+1,"
                    "status=? WHERE operation_id=?",
                    (PaperOperationStatus.VALIDATED.value, request.operation_id),
                )
                self._transition(
                    connection, request.operation_id, PaperOperationStatus.VALIDATED, now
                )

    def _dispatch(self, request: PaperOperationRequest) -> dict[str, object]:
        payload = request.payload
        if isinstance(payload, PaperPlaceOrderPayload):
            return self._place(request, payload)
        if isinstance(payload, PaperCancelOrderPayload):
            return self._cancel(request, payload)
        if isinstance(payload, PaperSettlePayload):
            return self._settle(request, payload)
        if isinstance(payload, PaperMarkPayload):
            return self._mark(request, payload)
        if isinstance(payload, PaperRecoverPayload):
            return self._recover(request, payload)
        raise AssertionError("unreachable operation payload")

    def _stock_order_rules(
        self, instrument: InstrumentRecord, payload: PaperPlaceOrderPayload,
        *, submitted_at: datetime,
    ) -> tuple[PaperInstrumentTradingFacts, InstrumentTradingUnitRule]:
        if payload.limit_price_milli_yuan is not None:
            raise _policy("Stock orders must keep the historical fen-only price contract")
        classification = self.references.trading_classification(instrument, visible_at=submitted_at)
        if (
            classification.board not in {"MAIN", "STAR", "CHINEXT", "BSE"}
            or classification.risk_status not in {"NORMAL", "RISK_WARNING"}
            or not classification.fixed_price_limit_eligible
            or not classification.suspension_status_verified
            or classification.suspended
        ):
            raise _needs_info("Instrument trading classification is unknown or excluded")
        if payload.market is Market.BJSE:
            raise _needs_info("BSE order-price rounding semantics are not yet frozen")
        unit = self.trading_rules.stock_unit(payload.market, payload.symbol, submitted_at)
        if unit.board != classification.board:
            raise _needs_info("Stock quantity rule disagrees with verified board")
        return classification, unit

    def _place(
        self, request: PaperOperationRequest, payload: PaperPlaceOrderPayload
    ) -> dict[str, object]:
        if payload.market is Market.INDEX:
            raise _policy("Index orders are not supported")
        if payload.validity is PaperOrderValidity.GTC:
            raise _needs_info("GTC is disabled until each session can re-freeze all PIT rules")
        local = request.requested_at.astimezone(_SHANGHAI)
        sessions = self.references.calendar(
            payload.market, payload.calendar_release_id, visible_at=request.requested_at
        )
        if any(
            item.exchange is not payload.market
            or item.available_to_system_at > request.requested_at
            for item in sessions
        ):
            raise _needs_info("Calendar release identity or availability is mismatched")
        session = next((item for item in sessions if item.session_date == local.date()), None)
        if session is None or not session.is_open:
            raise _policy("Order date is not a verified open trading session")
        if not _is_continuous_session_time(local.time()):
            raise _policy("Order was requested outside verified continuous sessions")
        instrument = self.references.instrument(
            payload.market,
            payload.symbol,
            payload.instrument_release_id,
            visible_at=request.requested_at,
        )
        if (
            instrument.market is not payload.market
            or instrument.symbol != payload.symbol
            or instrument.instrument_id != f"{payload.market.value}:{payload.symbol}"
            or instrument.available_to_system_at > request.requested_at
            or not instrument.tradable
            or instrument.status_date > local.date()
        ):
            raise _policy("Instrument is not proven tradable for the order session")
        stock_unit: InstrumentTradingUnitRule | None = None
        etf_rule: ETFInstrumentExecutionRule | None = None
        execution_policy_rule_version: str | None = None
        execution_policy_hash: str | None = None
        if instrument.instrument_type is InstrumentType.STOCK:
            classification, stock_unit = self._stock_order_rules(
                instrument, payload, submitted_at=request.requested_at,
            )
            fee_schedule = self.fee_schedule
            board = classification.board
            risk_status = classification.risk_status
            trading_rule_version = self.trading_rules.rule_version
            buy_lot_size = stock_unit.buy_lot_size
            sell_lot_size = stock_unit.sell_lot_size
            allow_odd_lot_full_exit = stock_unit.allow_odd_lot_full_exit
            tick_size_milli_yuan = 10
            settlement_cycle = stock_unit.settlement_cycle.value
            # Stock bindings keep the independent ETF execution-policy fields NULL.
            is_st = instrument.is_st
        elif instrument.instrument_type is InstrumentType.ETF:
            policy = self.etf_execution_policy
            if policy is None or not policy.execution_enabled:
                raise _needs_info(
                    "ETF paper execution is independently disabled; "
                    "read-only research remains available"
                )
            try:
                etf_rule = policy.rule_for(
                    instrument.instrument_id,
                    market=payload.market,
                    symbol=payload.symbol,
                    trade_date=local.date(),
                )
            except ValueError as exc:
                raise _needs_info(str(exc)) from exc
            if payload.limit_price_milli_yuan is None:
                raise _needs_info("ETF order requires an exact 0.001-CNY-capable limit price")
            if payload.limit_price_milli_yuan % etf_rule.tick_size_milli_yuan:
                raise _policy("ETF limit price is not aligned to the frozen instrument tick")
            if _milli_yuan_to_fen(payload.limit_price_milli_yuan) != payload.limit_price_fen:
                raise _policy("ETF fen and milli-yuan limit prices do not represent one price")
            lot_size = (
                etf_rule.buy_lot_size if payload.side.value == "BUY" else etf_rule.sell_lot_size
            )
            if payload.qty % lot_size:
                if not (
                    payload.side.value == "SELL"
                    and etf_rule.allow_odd_lot_full_exit
                    and self._is_full_position_exit(request.account_id, payload.symbol, payload.qty)
                ):
                    raise _policy("ETF order quantity violates the frozen instrument trading unit")
            fee_schedule = policy.fee_schedule
            board = "ETF"
            risk_status = "NORMAL"
            trading_rule_version = policy.rule_version
            buy_lot_size = etf_rule.buy_lot_size
            sell_lot_size = etf_rule.sell_lot_size
            allow_odd_lot_full_exit = etf_rule.allow_odd_lot_full_exit
            tick_size_milli_yuan = etf_rule.tick_size_milli_yuan
            settlement_cycle = etf_rule.settlement_cycle.value
            is_st = False
            execution_policy_rule_version = policy.rule_version
            execution_policy_hash = content_hash(policy.as_frozen_dict())
        else:
            raise _needs_info(
                "Paper order execution admits only STOCK or exactly governed ETF instruments"
            )
        if payload.fee_rule_version != fee_schedule.rule_version:
            raise _policy("Order fee rule does not match the instrument execution policy")
        if payload.market not in fee_schedule.applicable_markets:
            raise _policy("Fee schedule does not cover the order market")
        if local.date() < fee_schedule.effective_from:
            raise _policy("Fee schedule is not effective for the order session")
        daily = self.references.daily(
            payload.market,
            payload.symbol,
            payload.daily_release_id,
            visible_at=request.requested_at,
        )
        instrument_id = f"{payload.market.value}:{payload.symbol}"
        if any(
            item.market is not payload.market
            or item.symbol != payload.symbol
            or item.instrument_id != instrument_id
            or item.available_to_system_at > request.requested_at
            for item in daily
        ):
            raise _needs_info("Daily release identity or availability is mismatched")
        previous_open_date = max(
            (
                item.session_date
                for item in sessions
                if item.is_open and item.session_date < local.date()
            ),
            default=None,
        )
        prior = max(
            (item for item in daily if item.session_date < local.date()),
            key=lambda item: item.session_date,
            default=None,
        )
        if prior is None or previous_open_date is None or prior.session_date != previous_open_date:
            raise _needs_info(
                "Previous unadjusted close for the latest open session is unavailable"
            )
        if etf_rule is None:
            previous_close_fen = _yuan_to_fen(prior.close)
            previous_close_milli_yuan = previous_close_fen * 10
            limit_bps = self.trading_rules.price_limit_bps(
                market=payload.market,
                board=board,
                risk_status=risk_status,
                trade_date=local.date(),
            )
            lower, upper = _price_bounds(previous_close_fen, limit_bps)
            if not lower <= payload.limit_price_fen <= upper:
                raise _policy("Limit price breaches the verified board/ST price band")
        else:
            assert payload.limit_price_milli_yuan is not None
            previous_close_milli_yuan = _yuan_to_milli_yuan(prior.close)
            previous_close_fen = _milli_yuan_to_fen(previous_close_milli_yuan)
            limit_bps = etf_rule.price_limit_rate_bps
            lower_milli, upper_milli = _price_bounds_milli_yuan(
                previous_close_milli_yuan,
                limit_bps,
                etf_rule.tick_size_milli_yuan,
            )
            if not lower_milli <= payload.limit_price_milli_yuan <= upper_milli:
                raise _policy("ETF limit price breaches the frozen instrument price band")
        gross = _gross_fen(
            payload.qty,
            payload.limit_price_fen,
            payload.limit_price_milli_yuan,
        )
        commission = _commission(gross, fee_schedule)
        transfer = _round_fen(Decimal(gross) * fee_schedule.transfer_fee_rate)
        self._register_fee_schedule(fee_schedule)
        if self.etf_execution_policy is not None and etf_rule is not None:
            self._register_etf_execution_policy(self.etf_execution_policy)
        if stock_unit is not None:
            sell = payload.side.value == "SELL"
            balances = [0]
            if sell:
                # execute() holds ledger.atomic() across validation and reservation.
                with self.ledger.transaction() as connection:
                    position = connection.execute(
                        "SELECT qty_total,qty_available FROM position "
                        "WHERE account_id=? AND symbol=?",
                        (request.account_id, payload.symbol),
                    ).fetchone()
                balances = list(position) if position else [0]
            if not all(stock_unit.quantity_ranges(
                sell=sell, balance=int(balance), lower=payload.qty, upper=payload.qty,
            ) for balance in balances):
                raise _policy("Stock order violates effective declaration quantity rule")
        natural_lot = buy_lot_size if payload.side.value == "BUY" else sell_lot_size
        ledger_lot_size = natural_lot if payload.qty % natural_lot == 0 else 1
        order = self.ledger.place_order(
            account_id=request.account_id,
            client_request_id=request.operation_id,
            symbol=payload.symbol,
            side=payload.side,
            qty=payload.qty,
            limit_price_fen=payload.limit_price_fen,
            limit_price_milli_yuan=payload.limit_price_milli_yuan,
            fee_reserve_fen=commission + transfer,
            effective_rule_version=fee_schedule.rule_version,
            submitted_at=request.requested_at,
            lot_size=ledger_lot_size,
            position_identity=(payload.market, instrument.instrument_id),
        )
        stock_unit_hash = None
        if stock_unit is not None:
            ref = self.objects.put_json(stock_unit.model_dump(mode="json"))
            stock_unit_hash = ref.sha256
            trading_rule_version += "+unit-v2:" + ref.sha256
        expires_at = (
            datetime.combine(local.date(), time(15, 0), _SHANGHAI)
            if payload.validity is PaperOrderValidity.DAY
            else None
        )
        with self.ledger.transaction() as connection:
            authorization = connection.execute(
                "SELECT confirmation_id,key_id,confirmation_hash FROM "
                "paper_operation_confirmation WHERE operation_id=?",
                (request.operation_id,),
            ).fetchone()
            if authorization is None:
                raise _policy("Verified authorization receipt disappeared")
            row = connection.execute(
                "SELECT * FROM paper_order_rule_binding WHERE order_id=?", (order.order_id,)
            ).fetchone()
            values = (
                request.operation_id,
                payload.market.value,
                payload.symbol,
                instrument.instrument_id,
                instrument.instrument_type.value,
                board,
                risk_status,
                trading_rule_version,
                payload.validity.value,
                expires_at.isoformat() if expires_at else None,
                payload.calendar_release_id,
                payload.instrument_release_id,
                payload.daily_release_id,
                payload.fee_rule_version,
                paper_fee_schedule_hash(fee_schedule),
                self.trading_rules.rule_version if stock_unit else trading_rule_version,
                execution_policy_rule_version,
                execution_policy_hash,
                buy_lot_size,
                sell_lot_size,
                int(allow_odd_lot_full_exit),
                tick_size_milli_yuan,
                settlement_cycle,
                authorization["confirmation_id"],
                authorization["key_id"],
                authorization["confirmation_hash"],
                previous_close_fen,
                previous_close_milli_yuan,
                limit_bps,
                int(is_st),
            )
            guard_object_references(
                connection,
                required_hashes=[stock_unit_hash] if stock_unit_hash is not None else [],
                referenced_values=values,
            )
            if row is None:
                connection.execute(
                    "INSERT INTO paper_order_rule_binding(order_id,operation_id,market,symbol,"
                    "instrument_id,instrument_type,board,risk_status,trading_rule_version,validity,"
                    "expires_at,calendar_release_id,instrument_release_id,daily_release_id,"
                    "fee_rule_version,fee_schedule_hash,price_limit_rule_version,"
                    "execution_policy_rule_version,execution_policy_hash,buy_lot_size,"
                    "sell_lot_size,allow_odd_lot_full_exit,tick_size_milli_yuan,settlement_cycle,"
                    "confirmation_id,authorization_key_id,confirmation_hash,previous_close_fen,"
                    "previous_close_milli_yuan,price_limit_bps,is_st) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (order.order_id, *values),
                )
                connection.execute(
                    "INSERT INTO paper_order_transition(order_id,transition_seq,from_status,"
                    "to_status,source_operation_id,occurred_at) VALUES(?,1,NULL,?,?,?)",
                    (
                        order.order_id,
                        order.status.value,
                        request.operation_id,
                        request.requested_at.isoformat(),
                    ),
                )
            elif tuple(row)[1:] != values:
                raise _policy("Order policy snapshot identity collision")
        return {"order": order.model_dump(mode="json", exclude={"created_at"})}

    def _cancel(
        self, request: PaperOperationRequest, payload: PaperCancelOrderPayload
    ) -> dict[str, object]:
        before = self.ledger.get_order(payload.order_id)
        if before.account_id != request.account_id:
            raise _policy("Order belongs to another paper account")
        order = self.ledger.cancel_order(payload.order_id)
        self.ledger.record_order_transition(
            order.order_id,
            before.status,
            order.status,
            occurred_at=self.clock(),
            source_operation_id=request.operation_id,
        )
        return {"order": order.model_dump(mode="json", exclude={"created_at"})}

    def _settle(
        self, request: PaperOperationRequest, payload: PaperSettlePayload
    ) -> dict[str, object]:
        if payload.as_of > request.requested_at:
            raise _policy("Settlement as_of cannot be in the future")
        sessions = self.references.calendar(
            payload.market, payload.calendar_release_id, visible_at=request.requested_at
        )
        if any(
            item.exchange is not payload.market
            or item.available_to_system_at > request.requested_at
            for item in sessions
        ):
            raise _needs_info("Settlement calendar identity or availability is mismatched")
        open_dates = sorted(item.session_date for item in sessions if item.is_open)
        policy = {
            "calendar_release_id": payload.calendar_release_id,
            "open_dates": [item.isoformat() for item in open_dates],
            "as_of": payload.as_of.isoformat(),
        }
        policy_ref = self.objects.put_json(policy)
        verified_actions: list[tuple[CorporateActionObservation, str]] = []
        registered_actions: list[str] = []
        applied_actions: list[str] = []
        for release_id in payload.corporate_action_release_ids:
            actions = self.references.corporate_actions(
                payload.market, release_id, visible_at=request.requested_at
            )
            for action in actions:
                if action.market is not payload.market or action.instrument_id != (
                    f"{payload.market.value}:{action.symbol}"
                ):
                    raise _policy("Corporate-action instrument identity mismatch")
                if (
                    action.status is not CorporateActionStatus.TERMS_VERIFIED
                    or not action.ledger_eligible
                ):
                    raise _needs_info("Corporate action is not TERMS_VERIFIED and ledger eligible")
                verified_actions.append((action, release_id))
        verified_actions.sort(key=_corporate_action_sort_key)
        with self.ledger.atomic():
            settled = self.ledger.settle_buys_with_calendar(
                request.account_id,
                as_of=payload.as_of,
                open_session_dates=open_dates,
                calendar_release_id=payload.calendar_release_id,
                market=payload.market,
            )
            for action, release_id in verified_actions:
                applied = self.ledger.apply_verified_corporate_action(
                    request.account_id,
                    action,
                    release_id,
                    as_of=payload.as_of,
                )
                registered_actions.append(action.observation_id)
                if applied:
                    applied_actions.append(action.observation_id)
        with self.ledger.transaction() as connection:
            existing = connection.execute(
                "SELECT calendar_release_id,open_sessions_hash,policy_object_hash,as_of "
                "FROM paper_settlement_policy WHERE operation_id=?",
                (request.operation_id,),
            ).fetchone()
            expected = (
                payload.calendar_release_id,
                content_hash(policy["open_dates"]),
                policy_ref.sha256,
                payload.as_of.isoformat(),
            )
            if existing is not None and tuple(existing) != expected:
                raise _policy("Settlement policy identity collision")
            guard_object_references(connection, required_hashes=[policy_ref.sha256])
            if existing is None:
                connection.execute(
                    "INSERT INTO paper_settlement_policy(operation_id,calendar_release_id,"
                    "open_sessions_hash,policy_object_hash,as_of) VALUES(?,?,?,?,?)",
                    (request.operation_id, *expected),
                )
        return {
            "settled_qty": settled,
            "registered_action_ids": registered_actions,
            "applied_action_ids": applied_actions,
        }

    def _mark(self, request: PaperOperationRequest, payload: PaperMarkPayload) -> dict[str, object]:
        if payload.as_of > request.requested_at:
            raise _policy("Mark as_of cannot be in the future")
        held_symbols = {
            str(item["symbol"])
            for item in self.ledger.status(request.account_id)["positions"]
            if int(item["qty_total"]) > 0
        }
        with closing(self.state.connect()) as connection:
            identities = connection.execute(
                "SELECT symbol,market,instrument_id FROM paper_position_identity "
                "WHERE account_id=?",
                (request.account_id,),
            ).fetchall()
        identity_by_symbol = {str(row["symbol"]): row for row in identities}
        invalid_identity = sorted(
            symbol
            for symbol in held_symbols
            if symbol not in identity_by_symbol
            or identity_by_symbol[symbol]["instrument_id"]
            != f"{identity_by_symbol[symbol]['market']}:{symbol}"
        )
        if invalid_identity:
            raise PolicyError(
                "Mark position identity is missing or mismatched",
                failure_class=FailureClass.DATA_QUALITY,
                details={"invalid_identity_symbols": invalid_identity},
            )
        held_instrument_ids = {
            str(identity_by_symbol[symbol]["instrument_id"]) for symbol in held_symbols
        }
        provided_instrument_ids = set(payload.daily_release_ids)
        missing_instruments = sorted(held_instrument_ids - provided_instrument_ids)
        unexpected_instruments = sorted(provided_instrument_ids - held_instrument_ids)
        if missing_instruments or unexpected_instruments:
            raise PolicyError(
                "Mark requires one exact PIT release for every and only nonzero positions",
                failure_class=FailureClass.DATA_QUALITY,
                details={
                    "missing_instrument_ids": missing_instruments,
                    "unexpected_instrument_ids": unexpected_instruments,
                },
            )
        prices: dict[str, int] = {}
        prices_milli_yuan: dict[str, int] = {}
        for instrument_id, release_id in sorted(payload.daily_release_ids.items()):
            market_text, symbol = instrument_id.split(":", maxsplit=1)
            market = Market(market_text)
            rows = self.references.daily(market, symbol, release_id, visible_at=payload.as_of)
            if any(
                item.market is not market
                or item.symbol != symbol
                or item.instrument_id != instrument_id
                or item.available_to_system_at > payload.as_of
                for item in rows
            ):
                raise _needs_info("Mark release identity or availability is mismatched")
            eligible = [
                item
                for item in rows
                if item.session_close_at <= payload.as_of
                and item.available_to_system_at <= payload.as_of
            ]
            if not eligible:
                raise _policy(f"No unadjusted mark is available for {symbol}")
            exact_close = max(eligible, key=lambda item: item.session_date).close
            exact_milli = _yuan_to_milli_yuan(exact_close)
            prices_milli_yuan[symbol] = exact_milli
            prices[symbol] = _milli_yuan_to_fen(exact_milli)
        journal_before = self.ledger.status(request.account_id)["last_event_seq"]
        nav = self.ledger.portfolio_nav(
            request.account_id,
            prices,
            market_prices_milli_yuan=prices_milli_yuan,
            as_of=payload.as_of,
            require_all_prices=True,
        )
        journal_after = self.ledger.status(request.account_id)["last_event_seq"]
        if journal_after != journal_before:
            raise RuntimeError("paper mark unexpectedly mutated the journal")
        snapshot = {
            "operation_id": request.operation_id,
            "account_id": request.account_id,
            "as_of": payload.as_of.isoformat(),
            "prices_fen": prices,
            "prices_milli_yuan": prices_milli_yuan,
            "release_ids": payload.daily_release_ids,
            "nav": nav.model_dump(mode="json"),
        }
        snapshot_ref = self.objects.put_json(snapshot)
        nav_hash = content_hash(snapshot)
        mark_id = content_hash({"operation_id": request.operation_id, "nav_hash": nav_hash})
        with self.ledger.transaction() as connection:
            existing = connection.execute(
                "SELECT operation_id,account_id,as_of,prices_json,release_ids_json,nav_json,"
                "nav_hash,snapshot_object_hash FROM paper_mark_snapshot WHERE mark_id=?",
                (mark_id,),
            ).fetchone()
            expected = (
                request.operation_id,
                request.account_id,
                payload.as_of.isoformat(),
                canonical_json_bytes(prices).decode(),
                canonical_json_bytes(payload.daily_release_ids).decode(),
                canonical_json_bytes(nav.model_dump(mode="json")).decode(),
                nav_hash,
                snapshot_ref.sha256,
            )
            if existing is not None and tuple(existing) != expected:
                raise _policy("Mark snapshot identity collision")
            guard_object_references(
                connection, required_hashes=[snapshot_ref.sha256],
                referenced_values=payload.daily_release_ids,
            )
            if existing is None:
                connection.execute(
                    "INSERT INTO paper_mark_snapshot(mark_id,operation_id,account_id,as_of,"
                    "prices_json,release_ids_json,nav_json,nav_hash,snapshot_object_hash) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (mark_id, *expected),
                )
        return {"mark_id": mark_id, "nav": nav.model_dump(mode="json")}

    def _recover(
        self, request: PaperOperationRequest, payload: PaperRecoverPayload
    ) -> dict[str, object]:
        if payload.as_of > request.requested_at:
            raise _policy("Recovery as_of cannot be in the future")
        object_issues = self._paper_object_issues(request.account_id)
        if object_issues:
            result: dict[str, object] = {
                "status": "CORRUPT",
                "expired_order_count": 0,
                "issues": object_issues,
                "integrity": self.state.integrity_check(),
            }
        else:
            result = self.ledger.recover(
                request.account_id,
                as_of=payload.as_of,
                expire_day_orders=payload.expire_day_orders,
                source_operation_id=request.operation_id,
            )
        snapshot = {
            "operation_id": request.operation_id,
            "account_id": request.account_id,
            "result": result,
        }
        snapshot_ref = self.objects.put_json(snapshot)
        snapshot_hash = content_hash(snapshot)
        recovery_id = content_hash(
            {"operation_id": request.operation_id, "snapshot_hash": snapshot_hash}
        )
        with self.ledger.transaction() as connection:
            existing = connection.execute(
                "SELECT operation_id,status,snapshot_hash,snapshot_object_hash,created_at "
                "FROM paper_recovery_snapshot WHERE recovery_id=?",
                (recovery_id,),
            ).fetchone()
            expected = (
                request.operation_id,
                str(result["status"]),
                snapshot_hash,
                snapshot_ref.sha256,
                self.clock().astimezone(UTC).isoformat(),
            )
            guard_object_references(connection, required_hashes=[snapshot_ref.sha256])
            if existing is None:
                connection.execute(
                    "INSERT INTO paper_recovery_snapshot(recovery_id,operation_id,status,"
                    "snapshot_hash,snapshot_object_hash,created_at) VALUES(?,?,?,?,?,?)",
                    (recovery_id, *expected),
                )
            elif tuple(existing)[:4] != expected[:4]:
                raise _policy("Recovery snapshot identity collision")
        return cast(dict[str, object], result)

    def _paper_object_issues(self, account_id: str) -> list[str]:
        issues: list[str] = []
        with closing(self.state.connect()) as connection:
            operations = connection.execute(
                "SELECT r.operation_id,r.request_hash,r.request_object_hash,"
                "c.confirmation_hash,c.confirmation_object_hash,e.status,e.result_hash,"
                "e.report_object_hash,k.key_id,k.public_key_object_hash "
                "FROM paper_operation_request r "
                "JOIN paper_operation_confirmation c ON c.operation_id=r.operation_id "
                "LEFT JOIN paper_confirmation_key_binding k "
                "ON k.confirmation_id=c.confirmation_id "
                "JOIN paper_operation_execution e ON e.operation_id=r.operation_id "
                "WHERE r.account_id=?",
                (account_id,),
            ).fetchall()
            for row in operations:
                stored_confirmation: PaperUserConfirmation | None = None
                if not self.objects.verify(str(row["request_object_hash"])):
                    issues.append(f"REQUEST_OBJECT_CORRUPT:{row['operation_id']}")
                else:
                    try:
                        stored_request = PaperOperationRequest.model_validate_json(
                            self.objects.get_bytes(str(row["request_object_hash"]))
                        )
                        if paper_request_hash(stored_request) != row["request_hash"]:
                            issues.append(f"REQUEST_HASH_MISMATCH:{row['operation_id']}")
                    except ValidationError:
                        issues.append(f"REQUEST_OBJECT_INVALID:{row['operation_id']}")
                if not self.objects.verify(str(row["confirmation_object_hash"])):
                    issues.append(f"CONFIRMATION_OBJECT_CORRUPT:{row['operation_id']}")
                else:
                    try:
                        stored_confirmation = PaperUserConfirmation.model_validate_json(
                            self.objects.get_bytes(str(row["confirmation_object_hash"]))
                        )
                        if paper_confirmation_hash(stored_confirmation) != row["confirmation_hash"]:
                            issues.append(f"CONFIRMATION_HASH_MISMATCH:{row['operation_id']}")
                    except (OSError, ValidationError):
                        issues.append(f"CONFIRMATION_OBJECT_INVALID:{row['operation_id']}")
                if row["public_key_object_hash"] is None or not self.objects.verify(
                    str(row["public_key_object_hash"])
                ):
                    issues.append(f"AUTHORIZATION_KEY_OBJECT_CORRUPT:{row['operation_id']}")
                else:
                    try:
                        signature_valid = (
                            stored_confirmation is not None
                            and row["key_id"] == stored_confirmation.key_id
                            and paper_confirmation_signature_valid(
                                stored_confirmation,
                                self.objects.get_bytes(str(row["public_key_object_hash"])),
                            )
                        )
                    except OSError:
                        signature_valid = False
                    if not signature_valid:
                        issues.append(f"CONFIRMATION_SIGNATURE_INVALID:{row['operation_id']}")
                if row["status"] == PaperOperationStatus.COMPLETE.value and (
                    not row["report_object_hash"]
                    or not self.objects.verify(str(row["report_object_hash"]))
                ):
                    issues.append(f"REPORT_OBJECT_CORRUPT:{row['operation_id']}")
                elif row["status"] == PaperOperationStatus.COMPLETE.value:
                    try:
                        self._completed_report(str(row["operation_id"]))
                    except PolicyError:
                        issues.append(f"REPORT_BINDING_MISMATCH:{row['operation_id']}")
            object_queries = (
                (
                    "stock_declaration_unit",
                    "SELECT b.order_id,substr(b.trading_rule_version, "
                    "instr(b.trading_rule_version,'+unit-v2:')+9) AS unit_hash "
                    "FROM paper_order_rule_binding b JOIN order_record o ON o.order_id=b.order_id "
                    "WHERE o.account_id=? AND b.instrument_type='STOCK' "
                    "AND instr(b.trading_rule_version,'+unit-v2:')>0",
                    "order_id",
                    "unit_hash",
                ),
                (
                    "paper_fee_schedule_release",
                    "SELECT DISTINCT f.rule_version,f.schedule_object_hash "
                    "FROM paper_fee_schedule_release f "
                    "JOIN paper_order_rule_binding b ON b.fee_rule_version=f.rule_version "
                    "JOIN order_record o ON o.order_id=b.order_id WHERE o.account_id=?",
                    "rule_version",
                    "schedule_object_hash",
                ),
                (
                    "etf_execution_policy_release",
                    "SELECT DISTINCT p.rule_version,p.policy_object_hash "
                    "FROM etf_execution_policy_release p "
                    "JOIN paper_order_rule_binding b "
                    "ON b.execution_policy_rule_version=p.rule_version "
                    "JOIN order_record o ON o.order_id=b.order_id WHERE o.account_id=?",
                    "rule_version",
                    "policy_object_hash",
                ),
                (
                    "paper_replay_bar_commit",
                    "SELECT commit_id,commit_object_hash FROM paper_replay_bar_commit "
                    "WHERE account_id=?",
                    "commit_id",
                    "commit_object_hash",
                ),
                (
                    "paper_mark_snapshot",
                    "SELECT mark_id,snapshot_object_hash FROM paper_mark_snapshot "
                    "WHERE account_id=?",
                    "mark_id",
                    "snapshot_object_hash",
                ),
                (
                    "paper_settlement_policy",
                    "SELECT p.operation_id,p.policy_object_hash FROM paper_settlement_policy p "
                    "JOIN paper_operation_request r ON r.operation_id=p.operation_id "
                    "WHERE r.account_id=?",
                    "operation_id",
                    "policy_object_hash",
                ),
                (
                    "paper_recovery_snapshot",
                    "SELECT p.recovery_id,p.snapshot_object_hash FROM paper_recovery_snapshot p "
                    "JOIN paper_operation_request r ON r.operation_id=p.operation_id "
                    "WHERE r.account_id=?",
                    "recovery_id",
                    "snapshot_object_hash",
                ),
                (
                    "paper_corporate_action_application",
                    "SELECT p.action_observation_id,p.application_object_hash "
                    "FROM paper_corporate_action_application p "
                    "WHERE p.account_id=?",
                    "action_observation_id",
                    "application_object_hash",
                ),
            )
            for table, query, identity, object_column in object_queries:
                rows = connection.execute(query, (account_id,)).fetchall()
                for row in rows:
                    try:
                        verified = self.objects.verify(str(row[object_column]))
                    except ValueError:
                        verified = False
                    if not verified:
                        issues.append(f"OBJECT_CORRUPT:{table}:{row[identity]}")
        return issues

    def _register_fee_schedule(self, schedule: ReplayFeeSchedule) -> None:
        schedule_bytes = paper_fee_schedule_bytes(schedule)
        schedule_json = schedule_bytes.decode()
        schedule_hash = sha256_bytes(schedule_bytes)
        ref = self.objects.put_bytes(schedule_bytes)
        values = (
            schedule_hash,
            ref.sha256,
            schedule_json,
            schedule.effective_from.isoformat(),
            canonical_json_bytes([item.value for item in schedule.applicable_markets]).decode(),
        )
        with self.ledger.transaction() as connection:
            existing = connection.execute(
                "SELECT schedule_hash,schedule_object_hash,schedule_json,effective_from,"
                "markets_json "
                "FROM paper_fee_schedule_release WHERE rule_version=?",
                (schedule.rule_version,),
            ).fetchone()
            if existing is not None and tuple(existing) != values:
                raise _policy("Fee schedule version collision")
            guard_object_references(connection, required_hashes=[ref.sha256])
            if existing is None:
                connection.execute(
                    "INSERT INTO paper_fee_schedule_release(rule_version,schedule_hash,"
                    "schedule_object_hash,schedule_json,effective_from,markets_json,registered_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        schedule.rule_version,
                        *values,
                        self.clock().astimezone(UTC).isoformat(),
                    ),
                )

    def _register_etf_execution_policy(self, policy: ETFExecutionPolicy) -> None:
        policy_payload = policy.as_frozen_dict()
        policy_bytes = canonical_json_bytes(policy_payload)
        policy_hash = sha256_bytes(policy_bytes)
        ref = self.objects.put_bytes(policy_bytes)
        values = (
            policy_hash,
            ref.sha256,
            policy_bytes.decode(),
            int(policy.execution_enabled),
        )
        with self.ledger.transaction() as connection:
            existing = connection.execute(
                "SELECT policy_hash,policy_object_hash,policy_json,execution_enabled "
                "FROM etf_execution_policy_release WHERE rule_version=?",
                (policy.rule_version,),
            ).fetchone()
            if existing is not None and tuple(existing) != values:
                raise _policy("ETF execution policy version collision")
            guard_object_references(connection, required_hashes=[ref.sha256])
            if existing is None:
                connection.execute(
                    "INSERT INTO etf_execution_policy_release(rule_version,policy_hash,"
                    "policy_object_hash,policy_json,execution_enabled,registered_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (
                        policy.rule_version,
                        *values,
                        self.clock().astimezone(UTC).isoformat(),
                    ),
                )

    def _is_full_position_exit(self, account_id: str, symbol: str, qty: int) -> bool:
        return any(
            int(row["qty_available"]) == qty and int(row["qty_total"]) == qty
            for row in self.ledger.status(account_id)["positions"]
            if row["symbol"] == symbol
        )

    def _complete(self, report: PaperOperationReport) -> None:
        result_json = canonical_json_bytes(report.result).decode()
        result_hash = content_hash(report.result)
        report_ref = self.objects.put_json(report.model_dump(mode="json"))
        now = report.completed_at.isoformat()
        with self.ledger.transaction() as connection:
            existing = connection.execute(
                "SELECT status,result_hash,report_object_hash FROM paper_operation_execution "
                "WHERE operation_id=?",
                (report.operation_id,),
            ).fetchone()
            if existing is not None and existing["status"] == PaperOperationStatus.COMPLETE.value:
                if (
                    existing["result_hash"] != result_hash
                    or existing["report_object_hash"] != report_ref.sha256
                ):
                    raise _policy("Completed operation report identity collision")
                guard_object_references(connection, required_hashes=[report_ref.sha256])
                return
            cursor = connection.execute(
                "UPDATE paper_operation_execution SET status=?,result_json=?,result_hash=?,"
                "report_object_hash=?,completed_at=? WHERE operation_id=?",
                (
                    PaperOperationStatus.COMPLETE.value,
                    result_json,
                    result_hash,
                    report_ref.sha256,
                    now,
                    report.operation_id,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Paper operation execution disappeared")
            guard_object_references(
                connection, required_hashes=[report_ref.sha256], referenced_values=report.result,
            )
            self._transition(connection, report.operation_id, PaperOperationStatus.COMPLETE, now)

    def _finish_committed(
        self,
        request: PaperOperationRequest,
        request_hash: str,
        result: dict[str, object],
    ) -> PaperOperationReport:
        """Finalize a durable historical COMMITTED result without re-authorizing it."""

        with closing(self.state.connect()) as connection:
            row = connection.execute(
                "SELECT r.request_hash,c.confirmation_id FROM paper_operation_request r "
                "JOIN paper_operation_confirmation c ON c.operation_id=r.operation_id "
                "WHERE r.operation_id=?",
                (request.operation_id,),
            ).fetchone()
        if row is None or row["request_hash"] != request_hash:
            raise _policy("Committed operation request binding is missing or mismatched")
        completed_at = self.clock().astimezone(UTC)
        report = PaperOperationReport(
            created_at=completed_at,
            operation_id=request.operation_id,
            operation_type=request.payload.operation_type,
            account_id=request.account_id,
            status=PaperOperationStatus.RECOVERED,
            request_hash=request_hash,
            confirmation_id=str(row["confirmation_id"]),
            result=result,
            completed_at=completed_at,
        )
        with self.ledger.atomic():
            with self.ledger.transaction() as connection:
                self._transition(
                    connection,
                    request.operation_id,
                    PaperOperationStatus.RECOVERED,
                    completed_at.isoformat(),
                    reason_code="COMMITTED_RESULT_RESPONSE_RECOVERY",
                )
            self._complete(report)
        self._after_commit(report)
        return report

    def _after_commit(self, report: PaperOperationReport) -> None:
        """Response boundary hook used to prove retry-after-response-loss semantics."""

    def _commit_result(self, operation_id: str, result: dict[str, object]) -> None:
        result_json = canonical_json_bytes(result).decode()
        result_hash = content_hash(result)
        now = self.clock().astimezone(UTC).isoformat()
        with self.ledger.transaction() as connection:
            existing = connection.execute(
                "SELECT status,result_json,result_hash FROM paper_operation_execution "
                "WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
            if existing is None:
                raise RuntimeError("Paper operation execution disappeared")
            guard_object_references(connection, referenced_values=result)
            if existing["status"] in {
                PaperOperationStatus.COMMITTED.value,
                PaperOperationStatus.COMPLETE.value,
                PaperOperationStatus.RECOVERED.value,
            }:
                if (existing["result_json"], existing["result_hash"]) != (
                    result_json,
                    result_hash,
                ):
                    raise _policy("Committed operation result identity collision")
                return
            connection.execute(
                "UPDATE paper_operation_execution SET status=?,result_json=?,result_hash=? "
                "WHERE operation_id=?",
                (
                    PaperOperationStatus.COMMITTED.value,
                    result_json,
                    result_hash,
                    operation_id,
                ),
            )
            self._transition(connection, operation_id, PaperOperationStatus.COMMITTED, now)

    def _committed_result(self, operation_id: str) -> dict[str, object] | None:
        with closing(self.state.connect()) as connection:
            row = connection.execute(
                "SELECT status,result_json,result_hash FROM paper_operation_execution "
                "WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
        if row is None or row["status"] != PaperOperationStatus.COMMITTED.value:
            return None
        try:
            result = json.loads(str(row["result_json"]))
        except (TypeError, json.JSONDecodeError) as exc:
            raise _policy("Committed operation result cannot be decoded") from exc
        if not isinstance(result, dict) or content_hash(result) != row["result_hash"]:
            raise _policy("Committed operation result hash mismatch")
        return cast(dict[str, object], result)

    def _fail(
        self,
        operation_id: str,
        status: PaperOperationStatus,
        *,
        reason_code: str,
    ) -> None:
        now = self.clock().astimezone(UTC).isoformat()
        with self.ledger.transaction() as connection:
            current = connection.execute(
                "SELECT status FROM paper_operation_execution WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
            if current is None or current["status"] in {
                PaperOperationStatus.COMMITTED.value,
                PaperOperationStatus.COMPLETE.value,
                PaperOperationStatus.RECOVERED.value,
            }:
                return
            connection.execute(
                "UPDATE paper_operation_execution SET status=? WHERE operation_id=?",
                (status.value, operation_id),
            )
            self._transition(connection, operation_id, status, now, reason_code=reason_code)

    def _completed_report(self, operation_id: str) -> PaperOperationReport | None:
        with closing(self.state.connect()) as connection:
            row = connection.execute(
                "SELECT e.status,e.result_hash,e.report_object_hash,e.completed_at,"
                "r.account_id,r.operation_type,r.request_hash,c.confirmation_id "
                "FROM paper_operation_execution e "
                "JOIN paper_operation_request r ON r.operation_id=e.operation_id "
                "JOIN paper_operation_confirmation c ON c.operation_id=e.operation_id "
                "WHERE e.operation_id=?",
                (operation_id,),
            ).fetchone()
        if row is None or row["status"] != PaperOperationStatus.COMPLETE.value:
            return None
        if not row["report_object_hash"] or not self.objects.verify(str(row["report_object_hash"])):
            raise _policy("Completed operation report object hash mismatch")
        object_hash = str(row["report_object_hash"])
        try:
            report = PaperOperationReport.model_validate_json(self.objects.get_bytes(object_hash))
        except (ValueError, ValidationError) as exc:
            raise _policy("Completed operation report is corrupt") from exc
        expected_binding = (
            operation_id,
            str(row["operation_type"]),
            str(row["account_id"]),
            str(row["request_hash"]),
            str(row["confirmation_id"]),
            str(row["completed_at"]),
        )
        actual_binding = (
            report.operation_id,
            report.operation_type,
            report.account_id,
            report.request_hash,
            report.confirmation_id,
            report.completed_at.isoformat(),
        )
        if (
            actual_binding != expected_binding
            or report.status not in {PaperOperationStatus.COMPLETE, PaperOperationStatus.RECOVERED}
            or content_hash(report.result) != row["result_hash"]
        ):
            raise _policy("Completed operation report binding mismatch")
        return report

    @staticmethod
    def _transition(
        connection: sqlite3.Connection,
        operation_id: str,
        status: PaperOperationStatus,
        occurred_at: str,
        *,
        reason_code: str | None = None,
    ) -> None:
        latest = connection.execute(
            "SELECT status FROM paper_operation_transition WHERE operation_id=? "
            "ORDER BY transition_seq DESC LIMIT 1",
            (operation_id,),
        ).fetchone()
        if latest is not None and latest["status"] == status.value:
            return
        seq = int(
            connection.execute(
                "SELECT COALESCE(MAX(transition_seq),0)+1 "
                "FROM paper_operation_transition WHERE operation_id=?",
                (operation_id,),
            ).fetchone()[0]
        )
        connection.execute(
            "INSERT INTO paper_operation_transition(operation_id,transition_seq,status,"
            "reason_code,occurred_at) VALUES(?,?,?,?,?)",
            (operation_id, seq, status.value, reason_code, occurred_at),
        )


def paper_request_hash(request: PaperOperationRequest) -> str:
    payload = _strip_created_at(request.model_dump(mode="json"))
    payload.pop("operation_id", None)
    return sha256_bytes(canonical_json_bytes(payload))


def paper_request_bytes(request: PaperOperationRequest) -> bytes:
    """Exact immutable request bytes persisted in SQLite and ObjectStore."""

    return canonical_json_bytes(_strip_created_at(request.model_dump(mode="json")))


def paper_confirmation_hash(confirmation: PaperUserConfirmation) -> str:
    payload = _strip_created_at(confirmation.model_dump(mode="json"))
    payload.pop("confirmation_id", None)
    return sha256_bytes(canonical_json_bytes(payload))


def paper_confirmation_bytes(confirmation: PaperUserConfirmation) -> bytes:
    """Exact immutable confirmation bytes persisted in SQLite and ObjectStore."""

    return canonical_json_bytes(_strip_created_at(confirmation.model_dump(mode="json")))


def paper_confirmation_signing_bytes(confirmation: PaperUserConfirmation) -> bytes:
    """Domain-separated bytes verified by the production authorization boundary."""

    return _CONFIRMATION_DOMAIN + canonical_json_bytes(
        {
            "schema_version": confirmation.schema_version,
            "operation_id": confirmation.operation_id,
            "request_hash": confirmation.request_hash,
            "account_id": confirmation.account_id,
            "operation_type": confirmation.operation_type,
            "confirmed_at": confirmation.confirmed_at,
            "expires_at": confirmation.expires_at,
            "nonce": confirmation.nonce,
            "key_id": confirmation.key_id,
            "signature_algorithm": confirmation.signature_algorithm,
        }
    )


def paper_confirmation_signature_valid(
    confirmation: PaperUserConfirmation,
    public_key_pem: str | bytes,
) -> bool:
    """Reverify one frozen manual confirmation without relying on mutable config."""

    try:
        public_key = serialization.load_pem_public_key(
            public_key_pem.encode("utf-8") if isinstance(public_key_pem, str) else public_key_pem
        )
        signature = base64.b64decode(confirmation.signature_base64, validate=True)
        signed = paper_confirmation_signing_bytes(confirmation)
        if confirmation.signature_algorithm == "ED25519":
            if not isinstance(public_key, ed25519.Ed25519PublicKey):
                return False
            public_key.verify(signature, signed)
        else:
            if not isinstance(public_key, ec.EllipticCurvePublicKey) or not isinstance(
                public_key.curve,
                ec.SECP256R1,
            ):
                return False
            public_key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
    except (ValueError, TypeError, binascii.Error, InvalidSignature):
        return False
    return True


def paper_fee_schedule_bytes(schedule: ReplayFeeSchedule) -> bytes:
    return canonical_json_bytes(_strip_created_at(schedule.model_dump(mode="json")))


def paper_fee_schedule_hash(schedule: ReplayFeeSchedule) -> str:
    return sha256_bytes(paper_fee_schedule_bytes(schedule))


def load_paper_operation(path: Path) -> PaperOperationRequest:
    return PaperOperationRequest.model_validate_json(path.read_bytes())


def load_paper_confirmation(path: Path) -> PaperUserConfirmation:
    return PaperUserConfirmation.model_validate_json(path.read_bytes())


def _strip_created_at(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _strip_created_at(item) for key, item in value.items() if key != "created_at"}
    if isinstance(value, list):
        return [_strip_created_at(item) for item in value]
    return value


def _policy(message: str) -> PolicyError:
    return PolicyError(message, failure_class=FailureClass.POLICY_REJECTED)


def _needs_info(message: str) -> PolicyError:
    return PolicyError(message, failure_class=FailureClass.DATA_QUALITY)


def _corporate_action_sort_key(
    item: tuple[CorporateActionObservation, str],
) -> tuple[date, date, str, str]:
    action, release_id = item
    try:
        record_date = date.fromisoformat(action.structured_terms["dividRegistDate"])
        if action.ex_date is None:
            raise ValueError("missing ex date")
        effective_date = action.ex_date
        pay_date = action.structured_terms.get("dividPayDate")
        if pay_date:
            effective_date = max(effective_date, date.fromisoformat(pay_date))
    except (KeyError, ValueError) as exc:
        raise _needs_info("Corporate action lacks sortable exact dates") from exc
    return record_date, effective_date, action.observation_id, release_id


def _is_continuous_session_time(value: time) -> bool:
    return time(9, 30) <= value <= time(11, 30) or time(13, 0) <= value <= time(15, 0)


def _price_bounds(previous_close_fen: int, limit_bps: int) -> tuple[int, int]:
    rate = Decimal(limit_bps) / Decimal(10_000)
    lower = _round_fen(Decimal(previous_close_fen) * (Decimal(1) - rate))
    upper = _round_fen(Decimal(previous_close_fen) * (Decimal(1) + rate))
    return lower, upper


def _price_bounds_milli_yuan(
    previous_close_milli_yuan: int,
    limit_bps: int,
    tick_size_milli_yuan: int,
) -> tuple[int, int]:
    rate = Decimal(limit_bps) / Decimal(10_000)
    tick = Decimal(tick_size_milli_yuan)
    lower_ticks = (Decimal(previous_close_milli_yuan) * (Decimal(1) - rate) / tick).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    upper_ticks = (Decimal(previous_close_milli_yuan) * (Decimal(1) + rate) / tick).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return int(lower_ticks * tick), int(upper_ticks * tick)


def _commission(gross_fen: int, schedule: ReplayFeeSchedule) -> int:
    value = _round_fen(Decimal(gross_fen) * schedule.commission_rate)
    return max(value, schedule.minimum_commission_fen) if schedule.commission_rate else 0


def _round_fen(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _yuan_to_fen(value: Decimal) -> int:
    return _round_fen(value * 100)


def _yuan_to_milli_yuan(value: Decimal) -> int:
    scaled = value * Decimal(1000)
    if scaled != scaled.to_integral_value():
        raise _needs_info("ETF executable price is not exactly representable at 0.001 CNY")
    return int(scaled)


def _milli_yuan_to_fen(value: int) -> int:
    return _round_fen(Decimal(value) / Decimal(10))


def _gross_fen(qty: int, price_fen: int, price_milli_yuan: int | None) -> int:
    if price_milli_yuan is None:
        return qty * price_fen
    return _round_fen(Decimal(qty * price_milli_yuan) / Decimal(10))


__all__ = [
    "MarketReferencePaperVerifier",
    "PaperOperationService",
    "PaperReferenceVerifier",
    "load_paper_confirmation",
    "load_paper_operation",
    "paper_confirmation_hash",
    "paper_confirmation_signature_valid",
    "paper_request_hash",
]
