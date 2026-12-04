"""Narrow Tushare mappings into existing reference records and source-bound metrics."""
from __future__ import annotations

import calendar
import json
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from astock.core.hashing import canonical_json_bytes, content_hash, sha256_bytes
from astock.core.metric_registry import (
    tushare_metric_definition,
    validate_tushare_metric_semantics,
)
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.providers.tushare_structured import (
    DEFAULT_FIELDS,
    SHANGHAI,
    TushareQueryRequest,
    TushareStructuredProvider,
)
from astock.schemas import (
    CorporateActionObservation,
    CorporateActionStatus,
    DailyBarObservation,
    InstrumentRecord,
    InstrumentType,
    Market,
    SourceSnapshot,
    TradingSession,
)

_SUFFIX = {Market.XSHG: "SH", Market.XSHE: "SZ", Market.BJSE: "BJ"}
_EXCHANGE = {Market.XSHG: "SSE", Market.XSHE: "SZSE", Market.BJSE: "BSE"}


class TushareMetric(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    metric: str
    value: Decimal | None
    unit: Literal["CNY", "SHARE", "PERCENT", "RATIO", "INDEX"]
    period_basis: Literal["SESSION_END", "YTD", "MONTH", "QUARTER_YOY"]


class TushareMetricCapture(BaseModel):
    """Vendor observations, never an invented official release or historical vintage."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["tushare-metric-capture-v1", "tushare-metric-capture-v2"] = (
        "tushare-metric-capture-v1"
    )
    endpoint: Literal["daily_basic", "cn_gdp", "cn_cpi"]
    subject_id: str
    period: str
    available_to_system_at: AwareDatetime
    source_snapshot_id: str
    source_object_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    capture_artifact_id: str
    row_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    metrics: tuple[TushareMetric, ...]
    metric_definition_hashes: dict[str, str] = Field(
        default_factory=dict, exclude_if=lambda value: not value,
    )
    source_group: Literal["TUSHARE"] = "TUSHARE"
    source_class: Literal["SECONDARY_STRUCTURED"] = "SECONDARY_STRUCTURED"
    publication_time_precision: Literal["UNKNOWN"] = "UNKNOWN"
    historical_vintage_verified: Literal[False] = False
    formal_use_allowed: Literal[False] = False

    @model_validator(mode="after")
    def unique_metrics(self) -> TushareMetricCapture:
        if len({item.metric for item in self.metrics}) != len(self.metrics):
            raise ValueError("Metric capture contains duplicate fields")
        expected = {
            item.metric: tushare_metric_definition(self.endpoint, item.metric).definition_hash
            for item in self.metrics
        }
        if (
            self.schema_version == "tushare-metric-capture-v2" or self.metric_definition_hashes
        ) and self.metric_definition_hashes != expected:
            raise ValueError("Metric capture definition versions differ from registered semantics")
        return self

    @property
    def artifact_id(self) -> str:
        """Registered object identity includes capture time and serialized field values."""
        return "TushareMetricCapture:" + sha256_bytes(
            canonical_json_bytes(self.model_dump(mode="json"))
        )


class ValuationBatch(BaseModel):
    """Coverage is relative to the requested securities, including legal null multiples."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    session: date
    capture_artifact_id: str
    source_object_hash: str
    received_rows: int
    captures: dict[str, TushareMetricCapture]
    missing_instruments: tuple[str, ...]
    full_universe_proven: Literal[False] = False


class TushareReferenceProvider(TushareStructuredProvider):
    """Use one account quota/cache/raw store; complete releases remain service-owned."""

    provider_id = "tushare-reference"
    recorded_supported = False

    def fetch_instruments(
        self, market: Market, *, symbol: str | None = None, live: bool = False,
        listing_status: Literal["L", "D", "P", "G", "UN"] = "L",
    ) -> tuple[list[InstrumentRecord], SourceSnapshot]:
        if not live:
            raise ValueError("Tushare recorded reference acquisition is unavailable")
        if market not in _SUFFIX:
            raise ValueError("Tushare stock master requires a stock exchange")
        params = {"exchange": _EXCHANGE[market], "list_status": listing_status}
        if symbol is not None:
            params["ts_code"] = _code(symbol, market)
        request = TushareQueryRequest(endpoint="stock_basic", params=params)
        result, snapshot = self._capture(request)
        records = normalize_instruments(
            result["rows"], snapshot, market, symbol=symbol, listing_status=listing_status
        )
        return records, snapshot

    def fetch_daily_records(
        self, symbol: str, market: Market, start: date, end: date, *, live: bool = False,
    ) -> tuple[list[DailyBarObservation], SourceSnapshot]:
        if not live:
            raise ValueError("Tushare recorded reference acquisition is unavailable")
        request = TushareQueryRequest(endpoint="daily", params={
            "ts_code": _code(symbol, market),
            "start_date": start.strftime("%Y%m%d"), "end_date": end.strftime("%Y%m%d"),
        })
        result, snapshot = self._capture(request)
        return normalize_daily(result["rows"], snapshot, symbol, market, start, end), snapshot

    def fetch_calendar(
        self, market: Market, start: date, end: date, *, live: bool = False,
    ) -> tuple[list[TradingSession], SourceSnapshot]:
        if not live or market not in {Market.XSHG, Market.XSHE}:
            raise ValueError("Tushare calendar requires a live supported exchange")
        request = TushareQueryRequest(endpoint="trade_cal", params={
            "exchange": _EXCHANGE[market],
            "start_date": start.strftime("%Y%m%d"), "end_date": end.strftime("%Y%m%d"),
        })
        result, snapshot = self._capture(request)
        return normalize_calendar(result["rows"], snapshot, market, start, end), snapshot

    def fetch_corporate_action_hints(
        self, symbol: str, market: Market, start: date, end: date, *, live: bool = False,
    ) -> tuple[list[CorporateActionObservation], SourceSnapshot]:
        if not live:
            raise ValueError("Tushare recorded corporate actions are unavailable")
        # One security history request serves every bounded consumer via the shared cache.
        request = TushareQueryRequest(
            endpoint="dividend", params={"ts_code": _code(symbol, market)}, max_rows=2000,
        )
        result, snapshot = self._capture(request)
        return normalize_dividends(result["rows"], snapshot, symbol, market, start, end), snapshot

    def valuation_metrics(
        self, symbol: str, market: Market, session: date,
    ) -> TushareMetricCapture:
        subject = f"{market.value}:{symbol}"
        batch = self.valuation_metrics_batch([(symbol, market)], session)
        if subject in batch.captures:
            return batch.captures[subject]
        # The finite cross-section may omit a listed security. Resolve only that gap.
        request = TushareQueryRequest(endpoint="daily_basic", params={
            "ts_code": _code(symbol, market), "trade_date": session.strftime("%Y%m%d"),
        })
        result, snapshot = self._capture(request)
        if (len(result["rows"]) != 1 or result["rows"][0]["ts_code"] != _code(symbol, market)
                or result["rows"][0]["trade_date"] != session.strftime("%Y%m%d")):
            raise ValueError("Daily metrics require exactly one matching security/session row")
        if snapshot.available_to_system_at < datetime.combine(session, time(15), SHANGHAI):
            raise ValueError("Daily metrics cannot be consumed before session close")
        return self._metrics(result, snapshot, result["rows"][0], f"{market.value}:{symbol}")

    def valuation_metrics_batch(
        self, securities: list[tuple[str, Market]], session: date, *, refresh: bool = False,
    ) -> ValuationBatch:
        """Share one raw date capture and normalize only requested, uniquely identified rows."""
        requested = {
            _code(symbol, market): f"{market.value}:{symbol}" for symbol, market in securities
        }
        if not requested or len(requested) != len(securities):
            raise ValueError("batch requires distinct requested securities")
        day = session.strftime("%Y%m%d")
        request = TushareQueryRequest(endpoint="daily_basic", params={"trade_date": day},
                                      refresh=refresh, max_rows=10000)
        result, snapshot = self._capture(request)
        if snapshot.available_to_system_at < datetime.combine(session, time(15), SHANGHAI):
            raise ValueError("Daily metrics cannot be consumed before session close")
        seen: set[str] = set()
        selected = {}
        for row in result["rows"]:
            code = row["ts_code"]
            if row["trade_date"] != day or code in seen:
                raise ValueError("duplicate or foreign daily_basic security/session")
            seen.add(code)
            if code in requested:
                selected[requested[code]] = row
        captures = {
            subject: self._metrics(result, snapshot, row, subject)
            for subject, row in selected.items()
        }
        return ValuationBatch(
            session=session, capture_artifact_id=result["artifact_id"],
            source_object_hash=snapshot.object_sha256, received_rows=len(seen), captures=captures,
            missing_instruments=tuple(sorted(set(requested.values()) - captures.keys())),
        )

    def valuation_history(
        self, symbol: str, market: Market, start: date, end: date, *, refresh: bool = False,
    ) -> str:
        """One bounded raw version for a security's descriptive multiple history."""
        result, _ = self._capture(TushareQueryRequest(endpoint="daily_basic", params={
            "ts_code": _code(symbol, market), "start_date": start.strftime("%Y%m%d"),
            "end_date": end.strftime("%Y%m%d"),
        }, refresh=refresh))
        return str(result["artifact_id"])

    def macro_metrics(
        self, endpoint: Literal["cn_gdp", "cn_cpi"], period: str,
    ) -> TushareMetricCapture:
        parameter = "q" if endpoint == "cn_gdp" else "m"
        request = TushareQueryRequest(endpoint=endpoint, params={parameter: period})
        result, snapshot = self._capture(request)
        if len(result["rows"]) != 1:
            raise ValueError("Macro metrics require exactly one matching period")
        year = int(period[:4])
        month = int(period[-1]) * 3 if endpoint == "cn_gdp" else int(period[-2:])
        period_end = date(year, month, calendar.monthrange(year, month)[1])
        if snapshot.available_to_system_at.astimezone(SHANGHAI).date() <= period_end:
            raise ValueError("Macro period is not complete at capture")
        return self._metrics(result, snapshot, result["rows"][0], "CN")

    def _capture(
        self, request: TushareQueryRequest,
    ) -> tuple[dict[str, Any], SourceSnapshot]:
        result = self.query(request)
        if result["request"] != request.identity():
            raise ValueError("Tushare reference request identity mismatch")
        snapshot = self.state.get_snapshot(result["source_snapshot_id"])
        if (
            snapshot is None or not self.objects.verify(snapshot.object_sha256)
            or snapshot.object_sha256 != result["source_object_hash"]
        ):
            raise ValueError("Tushare raw reference provenance is incomplete")
        # Another same-source adapter may have populated the shared query cache.
        # Alias only the adapter identity; bytes and original capture time stay unchanged.
        if snapshot.source_id != self.provider_id:
            snapshot = snapshot.model_copy(update={
                "snapshot_id": f"{self.provider_id}:{snapshot.object_sha256}",
                "source_id": self.provider_id,
            })
            self.state.register_snapshot(snapshot)
        return result, snapshot

    def _metrics(
        self, result: dict[str, Any], snapshot: SourceSnapshot, row: dict[str, Any], subject: str,
    ) -> TushareMetricCapture:
        endpoint = result["request"]["endpoint"]
        fields = normalize_tushare_metrics(endpoint, row)
        capture = TushareMetricCapture(
            schema_version="tushare-metric-capture-v2",
            metric_definition_hashes={
                item.metric: tushare_metric_definition(endpoint, item.metric).definition_hash
                for item in fields
            },
            endpoint=endpoint, subject_id=subject,
            period=str(row.get("trade_date") or row.get("quarter") or row.get("month")),
            available_to_system_at=snapshot.available_to_system_at,
            source_snapshot_id=snapshot.snapshot_id,
            source_object_hash=snapshot.object_sha256,
            capture_artifact_id=result["artifact_id"], row_hash=content_hash(row),
            metrics=tuple(sorted(fields, key=lambda item: item.metric)),
        )
        ref = self.objects.put_json(capture.model_dump(mode="json"))
        self.state.register_artifact(
            artifact_id=capture.artifact_id,
            artifact_type="TushareMetricCapture", schema_version=capture.schema_version,
            object_hash=ref.sha256, input_hashes=[snapshot.object_sha256],
        )
        return capture


def historical_multiple_observations(
    state: StateStore, objects: ObjectStore, artifact_id: str, *, instrument: str,
    field: str, as_of: datetime,
) -> tuple[str, dict[date, Decimal | None]]:
    """Replay one bounded range directly from registered vendor bytes in a single pass."""
    record = state.artifact_record(artifact_id)
    if record is None or record["type"] != "TushareStructuredCapture":
        raise ValueError("historical sample requires registered daily_basic range")
    digest = str(record["object_hash"])
    capture = json.loads(objects.get_bytes(digest))
    request = capture["request"]
    params = request["params"]
    market, symbol = instrument.split(":")
    code = _code(symbol, Market(market))
    snapshot = state.get_snapshot(capture["source_snapshot_id"])
    if (request["endpoint"] != "daily_basic" or params.get("ts_code") != code
            or not {"start_date", "end_date"} <= params.keys()
            or snapshot is None or snapshot.object_sha256 != capture["source_object_hash"]
            or snapshot.available_to_system_at > as_of
            or snapshot.object_sha256 not in record["input_hashes"]):
        raise ValueError("historical multiple range source, instrument or availability mismatch")
    raw = json.loads(objects.get_bytes(snapshot.object_sha256))["data"]
    result: dict[date, Decimal | None] = {}
    for values in raw["items"]:
        row = dict(zip(raw["fields"], values, strict=True))
        day = datetime.strptime(row["trade_date"], "%Y%m%d").date()
        if (row["ts_code"] != code or day in result or field not in row
                or not params["start_date"] <= row["trade_date"] <= params["end_date"]
                or snapshot.available_to_system_at < datetime.combine(day, time(15), SHANGHAI)):
            raise ValueError("historical sample has duplicate or inconsistent source rows")
        result[day] = _decimal(row[field]) if row[field] is not None else None
    if len(result) != capture["record_count"]:
        raise ValueError("historical registered row count differs from raw sample")
    return digest, result


def load_metric_capture(
    state: StateStore, objects: ObjectStore, artifact_id: str, *, subject_id: str, as_of: datetime,
) -> TushareMetricCapture:
    record = state.artifact_record(artifact_id)
    if record is None or record["type"] != "TushareMetricCapture":
        raise ValueError("unknown normalized Tushare metric capture")
    digest = str(record["object_hash"])
    if not objects.verify(digest):
        raise ValueError("Tushare metric object hash mismatch")
    capture = TushareMetricCapture.model_validate_json(objects.get_bytes(digest))
    if as_of.tzinfo is None or capture.available_to_system_at > as_of:
        raise ValueError("Tushare metric capture unavailable at cutoff")
    if capture.subject_id != subject_id:
        raise ValueError("Tushare metric subject mismatch")
    snapshot = state.get_snapshot(capture.source_snapshot_id)
    if (
        snapshot is None or snapshot.object_sha256 != capture.source_object_hash
        or snapshot.available_to_system_at != capture.available_to_system_at
        or not objects.verify(capture.source_object_hash)
    ):
        raise ValueError("Tushare metric raw lineage mismatch")
    source = state.artifact_record(capture.capture_artifact_id)
    if source is None or source["type"] != "TushareStructuredCapture":
        raise ValueError("Tushare metric query capture missing")
    source_hash = str(source["object_hash"])
    if not objects.verify(source_hash):
        raise ValueError("Tushare query capture corrupt")
    query = json.loads(objects.get_bytes(source_hash))
    if (
        query["request"]["endpoint"] != capture.endpoint
        or query["source_object_hash"] != capture.source_object_hash
    ):
        raise ValueError("Tushare metric endpoint mismatch")
    raw = json.loads(objects.get_bytes(capture.source_object_hash))
    row = _select_metric_row(raw["data"], capture)
    if normalize_tushare_metrics(capture.endpoint, row) != capture.metrics:
        raise ValueError("Tushare metric normalization differs from original response")
    return capture


def _select_metric_row(data: dict[str, Any], capture: TushareMetricCapture) -> dict[str, Any]:
    """Filter by hashed identity fields before expensive canonical row hashing."""
    code = None
    if capture.endpoint == "daily_basic":
        market, symbol = capture.subject_id.split(":", 1)
        code = _code(symbol, Market(market))
    elif capture.subject_id != "CN":
        raise ValueError("Tushare macro subject must be CN")
    selected = []
    for item in data["items"]:
        row = dict(zip(data["fields"], item, strict=True))
        period = str(row.get("trade_date") or row.get("quarter") or row.get("month"))
        if period != capture.period or (code is not None and row.get("ts_code") != code):
            continue
        if content_hash(row) == capture.row_hash:
            selected.append(row)
    if len(selected) != 1:
        raise ValueError("Tushare metric normalization differs from original response")
    return selected[0]


def normalize_tushare_metrics(endpoint: str, row: dict[str, Any]) -> tuple[TushareMetric, ...]:
    fields: list[TushareMetric] = []
    if endpoint not in {"daily_basic", "cn_gdp", "cn_cpi"}:
        raise ValueError("unsupported normalized metric endpoint")
    if not set(row) <= set(DEFAULT_FIELDS[endpoint]):
        raise ValueError("Tushare metric field semantics are not reviewed")
    identity = {"ts_code", "trade_date", "quarter", "month"}
    for key, raw in row.items():
        if key in identity:
            continue
        unit: Literal["CNY", "SHARE", "PERCENT", "RATIO", "INDEX"]
        basis: Literal["SESSION_END", "YTD", "MONTH", "QUARTER_YOY"]
        multiplier = Decimal(1)
        if endpoint == "daily_basic":
            basis = "SESSION_END"
            if key in {"total_share", "float_share", "free_share"}:
                unit, multiplier = "SHARE", Decimal(10000)
            elif key in {"total_mv", "circ_mv"}:
                unit, multiplier = "CNY", Decimal(10000)
            elif key == "close":
                unit = "CNY"
            elif key in {"turnover_rate", "turnover_rate_f", "dv_ratio", "dv_ttm"}:
                unit = "PERCENT"
            else:
                unit = "RATIO"
        elif endpoint == "cn_gdp":
            unit = "PERCENT" if key.endswith("_yoy") else "CNY"
            basis = "QUARTER_YOY" if key == "gdp_yoy" else "YTD"
            multiplier = Decimal(1) if unit == "PERCENT" else Decimal(100000000)
        else:
            unit = "PERCENT" if key.endswith(("_yoy", "_mom")) else "INDEX"
            basis = "YTD" if key.endswith("_accu") else "MONTH"
        validate_tushare_metric_semantics(endpoint, key, unit=unit, period_basis=basis)
        value = None if raw is None else _decimal(raw) * multiplier
        fields.append(TushareMetric(metric=key, value=value, unit=unit, period_basis=basis))
    return tuple(sorted(fields, key=lambda item: item.metric))


def _code(symbol: str, market: Market) -> str:
    if market not in _SUFFIX or len(symbol) != 6 or not symbol.isdigit():
        raise ValueError("Tushare reference requires one exchange-qualified stock")
    return symbol + "." + _SUFFIX[market]


def _decimal(raw: object) -> Decimal:
    if isinstance(raw, bool):
        raise ValueError("Boolean is not a numeric observation")
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, TypeError) as exc:
        raise ValueError("Invalid numeric observation") from exc
    if not value.is_finite():
        raise ValueError("Non-finite numeric observation")
    return value


def normalize_instruments(
    rows: list[dict[str, Any]], snapshot: SourceSnapshot, market: Market, *,
    symbol: str | None = None, listing_status: str = "L",
) -> list[InstrumentRecord]:
    records: list[InstrumentRecord] = []
    seen: set[str] = set()
    for row in rows:
        code = str(row["ts_code"])
        security = str(row["symbol"])
        if (
            code != _code(security, market) or (symbol is not None and security != symbol)
            or row.get("exchange") != _EXCHANGE[market]
            or row.get("list_status") != listing_status or row.get("curr_type") != "CNY"
        ):
            raise ValueError("Tushare stock identity, listing state or currency mismatch")
        if security in seen:
            raise ValueError("Duplicate Tushare stock identity")
        seen.add(security)
        listing = _optional_date(row.get("list_date"))
        delisting = _optional_date(row.get("delist_date"))
        if listing and delisting and delisting < listing:
            raise ValueError("Delisting precedes listing")
        name = str(row["name"]).strip()
        if not name:
            raise ValueError("Instrument name is empty")
        records.append(InstrumentRecord(
            instrument_id=f"{market.value}:{security}", market=market, symbol=security,
            name=name, instrument_type=InstrumentType.STOCK, tradable=listing_status == "L",
            status_date=snapshot.available_to_system_at.astimezone(SHANGHAI).date(),
            is_st="ST" in name.upper(), listing_date=listing, delisting_date=delisting,
            source_snapshot_id=snapshot.snapshot_id,
            available_to_system_at=snapshot.available_to_system_at,
        ))
    return sorted(records, key=lambda item: item.instrument_id)


def normalize_calendar(
    rows: list[dict[str, Any]], snapshot: SourceSnapshot, market: Market,
    start: date, end: date,
) -> list[TradingSession]:
    if market not in {Market.XSHG, Market.XSHE}:
        raise ValueError("Unsupported Tushare calendar exchange")
    records: list[TradingSession] = []
    seen: set[date] = set()
    for row in rows:
        day = _optional_date(row["cal_date"])
        if (
            day is None or not start <= day <= end or day in seen
            or row["exchange"] != _EXCHANGE[market] or str(row["is_open"]) not in {"0", "1"}
        ):
            raise ValueError("Tushare calendar contains invalid or duplicate sessions")
        seen.add(day)
        records.append(TradingSession(
            created_at=snapshot.available_to_system_at,
            exchange=market, session_date=day, is_open=str(row["is_open"]) == "1",
            source_snapshot_id=snapshot.snapshot_id,
            available_to_system_at=snapshot.available_to_system_at,
        ))
    return sorted(records, key=lambda item: item.session_date)


def normalize_dividends(
    rows: list[dict[str, Any]], snapshot: SourceSnapshot, symbol: str, market: Market,
    start: date, end: date,
) -> list[CorporateActionObservation]:
    """Vendor implementation hints only; raw history retains every proposal and revision."""
    records: dict[str, CorporateActionObservation] = {}
    for row in rows:
        if row["ts_code"] != _code(symbol, market):
            raise ValueError("Tushare dividend security mismatch")
        if row["div_proc"] != "实施":
            continue
        announcement = (
            _optional_date(row.get("imp_ann_date")) or _optional_date(row.get("ann_date"))
        )
        ex_date = _optional_date(row.get("ex_date"))
        event_date = ex_date or announcement
        if event_date is None or not start <= event_date <= end:
            continue
        terms = {key: str(value) for key, value in row.items()
                 if key != "ts_code" and value is not None and value != ""}
        cash, stock, bonus, reserve = (
            _decimal(row[key]) if row.get(key) is not None else None
            for key in ("cash_div_tax", "stk_div", "stk_bo_rate", "stk_co_rate")
        )
        if any(value is not None and value < 0 for value in (cash, stock, bonus, reserve)):
            raise ValueError("Tushare dividend amount cannot be negative")
        if any(value is not None and value > 0 for value in (stock, bonus, reserve)):
            action_type = "STOCK_DISTRIBUTION_HINT"
        elif cash is not None and cash > 0:
            action_type = "CASH_DIVIDEND_HINT"
        else:
            action_type = "DISTRIBUTION_HINT"
        period = _optional_date(row.get("end_date"))
        observation_id = content_hash({
            "source": snapshot.object_sha256, "row": row, "mapping": "tushare-dividend-v1",
        })
        records[observation_id] = CorporateActionObservation(
            created_at=snapshot.available_to_system_at,
            observation_id=observation_id, instrument_id=f"{market.value}:{symbol}",
            market=market, symbol=symbol, action_type=action_type,
            report_period=str(period.year) if period else None,
            announcement_date=announcement, ex_date=ex_date,
            status=CorporateActionStatus.DISCOVERED_STRUCTURED, structured_terms=terms,
            source_snapshot_id=snapshot.snapshot_id,
            available_to_system_at=snapshot.available_to_system_at, ledger_eligible=False,
        )
    return sorted(records.values(), key=lambda item: (item.ex_date or item.announcement_date
                  or date.min, item.observation_id))


def normalize_daily(
    rows: list[dict[str, Any]], snapshot: SourceSnapshot, symbol: str, market: Market,
    start: date, end: date,
) -> list[DailyBarObservation]:
    records: list[DailyBarObservation] = []
    seen: set[date] = set()
    for row in rows:
        session = datetime.strptime(str(row["trade_date"]), "%Y%m%d").date()
        if row["ts_code"] != _code(symbol, market) or not start <= session <= end:
            raise ValueError("Tushare daily row is outside the identity/window")
        if session in seen:
            raise ValueError("Duplicate or revised Tushare daily row is ambiguous")
        seen.add(session)
        records.append(DailyBarObservation(
            observation_id=content_hash({
                "source": snapshot.object_sha256, "row": row, "mapping": "tushare-daily-v1",
            }),
            instrument_id=f"{market.value}:{symbol}", market=market, symbol=symbol,
            session_date=session, session_close_at=datetime.combine(session, time(15), SHANGHAI),
            open=_decimal(row["open"]), high=_decimal(row["high"]),
            low=_decimal(row["low"]), close=_decimal(row["close"]),
            previous_close=None if row.get("pre_close") is None else _decimal(row["pre_close"]),
            volume=_decimal(row["vol"]) * 100, amount=_decimal(row["amount"]) * 1000,
            source_snapshot_id=snapshot.snapshot_id,
            available_to_system_at=snapshot.available_to_system_at,
        ))
    return sorted(records, key=lambda item: item.session_date)


def _optional_date(raw: object) -> date | None:
    return None if raw is None or raw == "" else datetime.strptime(str(raw), "%Y%m%d").date()
