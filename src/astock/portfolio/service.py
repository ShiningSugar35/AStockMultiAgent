"""Deterministic portfolio diagnostics and constrained allocation proposals."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from math import sqrt
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from astock.core.errors import PolicyError, ProviderError
from astock.core.hashing import canonical_json_bytes, content_hash, sha256_bytes
from astock.core.object_store import ObjectStore
from astock.core.project_root import resolve_project_root
from astock.core.state import StateStore
from astock.market_data.reference import MarketReferenceService
from astock.paper_trading.ledger import LedgerService
from astock.paper_trading.operation import MarketReferencePaperVerifier
from astock.portfolio.allocation import AllocationContext, ReturnBasis
from astock.portfolio.allocators import (
    PortfolioAllocatorRegistry,
    default_portfolio_allocator_registry,
    load_portfolio_allocator_policy,
)
from astock.portfolio.analytics import (
    AlignedPortfolioData,
    align_return_histories,
    benchmark_beta,
    constrain_scores,
    hierarchical_risk_weights,
    minimum_variance_weights,
    portfolio_risk_statistics,
    risk_window,
)
from astock.portfolio.total_return import build_total_return_research_series
from astock.schemas.committee import CommitteeRuleConfig, TradeProtocolOutcome
from astock.schemas.market import Market
from astock.schemas.portfolio import (
    PortfolioAllocationConstraints,
    PortfolioAllocationProposal,
    PortfolioAnalysisReport,
    PortfolioAnalysisRequest,
    PortfolioAnalysisStatus,
    PortfolioAssetRisk,
    PortfolioConstructionReport,
    PortfolioConstructionRequest,
    PortfolioHoldingInput,
    PortfolioRiskMetrics,
    PortfolioRiskWindow,
)
from astock.schemas.reference_data import (
    CorporateActionStatus,
    DatasetReleaseManifest,
    ReferenceCoverageStatus,
    ReferenceDatasetKind,
)
from astock.schemas.research_runtime import ClassifiedTradeProtocol, TradingClassificationRelease

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_ANNUALIZATION = 252.0
_CURRENT_LIVE_TOLERANCE = timedelta(minutes=10)


@dataclass(frozen=True, slots=True)
class _History:
    company_id: str
    market: Market
    closes_by_date: dict[str, float]
    latest_close_fen: int
    release_id: str
    release_object_hash: str
    cutoff_at: datetime
    average_daily_amount_cny: float | None = None
    research_closes_by_date: dict[str, float] | None = None
    corporate_action_release_id: str | None = None
    corporate_action_release_object_hash: str | None = None
    research_series_warning_codes: tuple[str, ...] = ()
    trading_sessions: tuple[str, ...] = ()


_Aligned = AlignedPortfolioData


class PortfolioService:
    """Evaluate portfolios and compare robust long-only construction proposals."""

    def __init__(
        self,
        state: StateStore,
        objects: ObjectStore,
        reference: MarketReferenceService,
        committee_rules: CommitteeRuleConfig,
        *,
        allocator_registry: PortfolioAllocatorRegistry | None = None,
        allocator_policy_path: Path | None = None,
    ) -> None:
        self.state = state
        self.objects = objects.bind_state(state)
        self.reference = reference
        self.committee_rules = committee_rules
        self.verifier = MarketReferencePaperVerifier(reference)
        self.ledger = LedgerService(state, objects)
        self.allocator_registry = allocator_registry or default_portfolio_allocator_registry()
        policy_path = allocator_policy_path or (
            resolve_project_root(module_file=Path(__file__))
            / "configs"
            / "portfolio_allocators.yaml"
        )
        self.allocator_policy = load_portfolio_allocator_policy(policy_path)
        missing_methods = set(self.allocator_policy.enabled_methods) - set(
            self.allocator_registry.methods()
        )
        if missing_methods:
            raise ValueError(f"portfolio allocator plugins are missing: {sorted(missing_methods)}")

    def analyze(self, request: PortfolioAnalysisRequest) -> PortfolioAnalysisReport:
        request_artifact, request_hash = self._freeze_input(
            "PortfolioAnalysisRequest",
            request.schema_version,
            request.model_dump(mode="json"),
        )
        try:
            holdings, account_snapshot_id, account_snapshot_hash = self._resolve_holdings(request)
        except (PolicyError, RuntimeError, ValueError) as exc:
            return self._analysis_needs_info(
                request,
                request_artifact,
                request_hash,
                [self._reason_code(exc)],
            )
        source_ids = [request_artifact]
        source_hashes = [request_hash]
        if account_snapshot_id and account_snapshot_hash:
            source_ids.append(account_snapshot_id)
            source_hashes.append(account_snapshot_hash)
        if not holdings:
            report = PortfolioAnalysisReport(
                report_id="portfolio-analysis:"
                + content_hash({"request_hash": request_hash, "status": "EMPTY"}),
                portfolio_id=request.portfolio_id,
                as_of=request.as_of,
                data_cutoff_at=request.as_of,
                status=PortfolioAnalysisStatus.EMPTY,
                common_session_count=0,
                assets=[],
                warning_codes=[],
                hard_breach_codes=[],
                source_artifact_ids=sorted(source_ids),
                source_object_hashes=sorted(source_hashes),
                created_at=request.as_of,
            )
            self._persist_report(report, source_hashes, "portfolio-analysis")
            return report

        try:
            histories: list[_History] = []
            cutoff = request.as_of
            target = max((request.lookback_sessions, *request.comparison_windows))
            for holding in holdings:
                history = self._history(
                    holding.company_id,
                    holding.market,
                    as_of=cutoff,
                    lookback_sessions=target,
                    minimum_sessions=request.minimum_common_sessions,
                    live=request.live,
                    allow_live_capture=True,
                    return_end=request.return_end_session,
                    price_only=request.return_basis == "PRICE_ONLY",
                )
                cutoff = max(cutoff, history.cutoff_at)
                histories.append(history)
                source_ids.append(f"market-reference:{history.release_id}")
                source_hashes.append(history.release_object_hash)
                if (
                    history.corporate_action_release_id
                    and history.corporate_action_release_object_hash
                ):
                    source_ids.append(f"market-reference:{history.corporate_action_release_id}")
                    source_hashes.append(history.corporate_action_release_object_hash)
            benchmark = self._analysis_benchmark(request, cutoff, target)
            if benchmark is not None:
                cutoff = max(cutoff, benchmark.cutoff_at)
                source_ids.append(benchmark.release_id if benchmark.release_id.startswith(
                    "TushareStructuredCapture:") else f"market-reference:{benchmark.release_id}")
                source_hashes.append(benchmark.release_object_hash)
            holdings = self._materialize_account_weights(
                request,
                holdings,
                histories,
                cutoff=cutoff,
            )
            aligned = self._align(
                histories,
                benchmark,
                lookback_sessions=request.lookback_sessions,
                minimum_sessions=request.minimum_common_sessions,
            )
            report = self._analysis_report(
                request=request,
                holdings=holdings,
                histories=histories,
                benchmark=benchmark,
                aligned=aligned,
                data_cutoff_at=cutoff,
                source_ids=source_ids,
                source_hashes=source_hashes,
            )
        except (PolicyError, ValueError, np.linalg.LinAlgError) as exc:
            return self._analysis_needs_info(
                request,
                request_artifact,
                request_hash,
                [self._reason_code(exc)],
                source_ids=source_ids,
                source_hashes=source_hashes,
            )
        self._persist_report(report, report.source_object_hashes, "portfolio-analysis")
        return report

    def analyze_with_price_fallback(
        self, request: PortfolioAnalysisRequest,
    ) -> PortfolioAnalysisReport:
        """Keep the failed action audit linked to separately labelled raw-price diagnostics."""
        gross = self.analyze(request)
        if (request.return_basis != "VERIFIED_GROSS_TOTAL_RETURN"
                or "PORTFOLIO_CORPORATE_ACTION_REVIEW_REQUIRED" not in gross.warning_codes):
            return gross
        price_request = request.model_copy(update={
            "return_basis": "PRICE_ONLY", "benchmark_symbol": "000300",
            "benchmark_capture_id": None,
        })
        price = self.analyze(price_request)
        evidence_id = f"PortfolioAnalysisReport:{gross.report_id}"
        evidence = self.state.artifact_record(evidence_id)
        if evidence is None:
            raise ValueError("gross-return risk report is missing from the artifact registry")
        evidence_hash = str(evidence["object_hash"])
        report = price.model_copy(update={
            "report_id": "portfolio-analysis:" + content_hash(
                {"gross": gross.report_id, "price": price.report_id}
            ),
            "requested_benchmark_symbol": request.benchmark_symbol,
            "warning_codes": sorted(
                {*price.warning_codes, *gross.warning_codes, "PRICE_ONLY_FALLBACK"}
            ),
            "source_artifact_ids": sorted({*price.source_artifact_ids, evidence_id}),
            "source_object_hashes": sorted({*price.source_object_hashes, evidence_hash}),
        })
        self._persist_report(report, report.source_object_hashes, "portfolio-analysis")
        return report

    def compare_feasible_portfolios(
        self, request: PortfolioAnalysisRequest, weights_by_variant: dict[str, dict[str, float]],
    ) -> dict[str, Any]:
        """Compare frozen feasible baskets on identical versions. Acquisition stays upstream."""
        if request.live or not request.holdings:
            raise ValueError("risk comparison requires frozen holdings and offline inputs")
        markets = {holding.company_id: holding.market for holding in request.holdings}
        symbols = sorted(set().union(*(weights.keys() for weights in weights_by_variant.values())))
        if set(symbols) - set(markets):
            raise ValueError("portfolio variant outside the frozen roster")
        for weights in weights_by_variant.values():
            invalid_weight = any(not np.isfinite(w) or w <= 0 for w in weights.values())
            if invalid_weight or sum(weights.values()) > 1.0000001:
                raise ValueError("variant requires positive nominal fractions of total capital")
        windows = sorted({request.lookback_sessions, *request.comparison_windows})
        histories = {}
        missing = {}
        basis = request.return_basis
        for price_only in ([True] if basis == "PRICE_ONLY" else [False, True]):
            histories.clear()
            missing.clear()
            for code in symbols:
                try:
                    histories[code] = self._history(
                        code, markets[code], as_of=request.as_of, lookback_sessions=max(windows),
                        minimum_sessions=2, live=False, allow_live_capture=False,
                        return_end=request.return_end_session, price_only=price_only,
                    )
                except (PolicyError, ValueError) as exc:
                    missing[code] = self._reason_code(exc)
            if price_only:
                basis = "PRICE_ONLY"
            if "PORTFOLIO_CORPORATE_ACTION_REVIEW_REQUIRED" not in missing.values():
                break
        selected = request if basis == request.return_basis else request.model_copy(update={
            "return_basis": basis, "benchmark_symbol": "000300", "benchmark_capture_id": None,
        })
        benchmark = self._analysis_benchmark(selected, request.as_of, max(windows))
        versions = {
            "estimator": "adjacent-open-sessions-ledoit-wolf-v2", "return_basis": basis,
            "calendar_version": self.reference.official_calendar.config.schema_version,
            "benchmark": benchmark.company_id if benchmark else None,
            "benchmark_hash": benchmark.release_object_hash if benchmark else None,
            "assets": {code: [h.release_object_hash, h.corporate_action_release_object_hash]
                       for code, h in histories.items()},
        }
        results = {}
        for variant, mapping in weights_by_variant.items():
            codes = sorted(mapping)
            comparison = []
            reasons = {missing[key] for key in codes if key in missing}
            if not reasons and codes:
                vector = np.asarray([mapping[code] for code in codes])
                for target in windows:
                    try:
                        data = self._align([histories[key] for key in codes], benchmark,
                                           lookback_sessions=target, minimum_sessions=2)
                        comparison.append(risk_window(
                            data, vector, target=target,
                            downside_threshold=request.downside_threshold,
                            input_versions=versions,
                        ).model_dump(mode="json"))
                    except ValueError as exc:
                        reasons.add(self._reason_code(exc))
            results[variant] = {"weights": mapping, "windows": comparison, "gaps": sorted(reasons)}
        return {"versions": versions, "missing": missing, "variants": results}

    def construct(self, request: PortfolioConstructionRequest) -> PortfolioConstructionReport:
        request_artifact, request_hash = self._freeze_input(
            "PortfolioConstructionRequest",
            request.schema_version,
            request.model_dump(mode="json"),
        )
        source_ids = [request_artifact]
        source_hashes = [request_hash]
        admitted: list[tuple[str, Market, str]] = []
        rejected: list[str] = []
        warnings: set[str] = {"RISK_GROUP_IS_CALLER_SUPPLIED"}
        for candidate in request.candidates:
            try:
                protocol, classification, protocol_hash, classification_hash = (
                    self._portfolio_candidate(
                        candidate.classified_protocol_artifact_id, request.as_of
                    )
                )
                if protocol.company_id != candidate.company_id:
                    raise ValueError("classified protocol company mismatch")
                admitted.append((candidate.company_id, classification.market, candidate.risk_group))
                source_ids.extend(
                    [
                        candidate.classified_protocol_artifact_id,
                        protocol.trading_classification_artifact_id,
                    ]
                )
                source_hashes.extend([protocol_hash, classification_hash])
            except (OSError, ValueError):
                rejected.append(candidate.company_id)
        admitted.sort(key=lambda item: item[0])
        if len(admitted) < 2:
            report = PortfolioConstructionReport(
                report_id="portfolio-construction:"
                + content_hash(
                    {
                        "request_hash": request_hash,
                        "admitted": [item[0] for item in admitted],
                        "rejected": sorted(rejected),
                    }
                ),
                portfolio_id=request.portfolio_id,
                as_of=request.as_of,
                data_cutoff_at=request.as_of,
                status=PortfolioAnalysisStatus.NEEDS_INFO,
                proposals=[],
                admitted_company_ids=sorted(item[0] for item in admitted),
                rejected_company_ids=sorted(rejected),
                common_session_count=0,
                warning_codes=sorted({*warnings, "AT_LEAST_TWO_APPROVED_CANDIDATES_REQUIRED"}),
                source_artifact_ids=sorted(set(source_ids)),
                source_object_hashes=sorted(set(source_hashes)),
                created_at=request.as_of,
            )
            self._persist_report(report, report.source_object_hashes, "portfolio-construction")
            return report

        histories: list[_History] = []
        try:
            for company_id, market, _ in admitted:
                try:
                    history = self._history(
                        company_id, market, as_of=request.as_of,
                        lookback_sessions=request.lookback_sessions,
                        minimum_sessions=request.minimum_common_sessions,
                        live=False, allow_live_capture=False,
                    )
                except (PolicyError, ValueError) as exc:
                    rejected.append(company_id)
                    warnings.add(f"{company_id}:{self._reason_code(exc)}")
                    continue
                histories.append(history)
                source_ids.append(f"market-reference:{history.release_id}")
                source_hashes.append(history.release_object_hash)
                if (
                    history.corporate_action_release_id
                    and history.corporate_action_release_object_hash
                ):
                    source_ids.append(f"market-reference:{history.corporate_action_release_id}")
                    source_hashes.append(history.corporate_action_release_object_hash)
                warnings.update(history.research_series_warning_codes)
            admitted = [item for item in admitted if item[0] not in rejected]
            if len(admitted) < 2:
                raise ValueError("fewer than two candidates have verified return histories")
            benchmark = self._history(
                request.benchmark_symbol,
                request.benchmark_market,
                as_of=request.as_of,
                lookback_sessions=request.lookback_sessions,
                minimum_sessions=request.minimum_common_sessions,
                live=False,
                allow_live_capture=False,
            )
            source_ids.append(f"market-reference:{benchmark.release_id}")
            source_hashes.append(benchmark.release_object_hash)
            aligned = self._align(
                histories,
                benchmark,
                lookback_sessions=request.lookback_sessions,
                minimum_sessions=request.minimum_common_sessions,
            )
            if np.max(np.abs(aligned.asset_returns)) > 0.35:
                raise ValueError(
                    "research return history contains a material residual jump requiring "
                    "data/corporate-action review"
                )
            groups = {company_id: group for company_id, _, group in admitted}
            target = min(
                float(request.target_total_exposure or self.committee_rules.max_total_exposure),
                float(self.committee_rules.max_total_exposure),
                len(admitted) * float(self.committee_rules.max_single_position),
            )
            return_basis: ReturnBasis = (
                "VERIFIED_GROSS_TOTAL_RETURN"
                if all(item.corporate_action_release_id for item in histories)
                else "PRICE_ONLY"
            )
            proposals = self._proposals(
                aligned, groups, target, assumptions=request.allocation_constraints,
                return_basis=return_basis,
            )
            report = PortfolioConstructionReport(
                report_id="portfolio-construction:"
                + content_hash(
                    {
                        "request_hash": request_hash,
                        "source_hashes": sorted(set(source_hashes)),
                        "proposals": [item.model_dump(mode="json") for item in proposals],
                    }
                ),
                portfolio_id=request.portfolio_id,
                as_of=request.as_of,
                data_cutoff_at=request.as_of,
                status=PortfolioAnalysisStatus.READY,
                proposals=proposals,
                admitted_company_ids=sorted(item[0] for item in admitted),
                rejected_company_ids=sorted(rejected),
                common_session_count=aligned.common_session_count,
                warning_codes=sorted(warnings),
                source_artifact_ids=sorted(set(source_ids)),
                source_object_hashes=sorted(set(source_hashes)),
                created_at=request.as_of,
            )
        except (PolicyError, ValueError, np.linalg.LinAlgError) as exc:
            warnings.add(self._reason_code(exc))
            report = PortfolioConstructionReport(
                report_id="portfolio-construction:"
                + content_hash(
                    {
                        "request_hash": request_hash,
                        "warnings": sorted(warnings),
                        "sources": sorted(set(source_hashes)),
                    }
                ),
                portfolio_id=request.portfolio_id,
                as_of=request.as_of,
                data_cutoff_at=request.as_of,
                status=PortfolioAnalysisStatus.NEEDS_INFO,
                proposals=[],
                admitted_company_ids=sorted(item[0] for item in admitted),
                rejected_company_ids=sorted(rejected),
                common_session_count=0,
                warning_codes=sorted(warnings),
                source_artifact_ids=sorted(set(source_ids)),
                source_object_hashes=sorted(set(source_hashes)),
                created_at=request.as_of,
            )
        self._persist_report(report, report.source_object_hashes, "portfolio-construction")
        return report

    def status(self, portfolio_id: str, *, construction: bool = False) -> dict[str, Any]:
        scope = "portfolio-construction" if construction else "portfolio-analysis"
        checkpoint = self.state.get_checkpoint(scope, portfolio_id)
        if checkpoint is None:
            return {"status": "NOT_RUN", "portfolio_id": portfolio_id, "scope": scope}
        return {
            "status": checkpoint["status"],
            "portfolio_id": portfolio_id,
            "scope": scope,
            "artifact_id": checkpoint["cursor"].get("artifact_id"),
            "object_hash": checkpoint.get("object_hash"),
        }

    def audit(self, artifact_id: str) -> dict[str, Any]:
        record = self.state.artifact_record(artifact_id)
        findings: set[str] = set()
        if record is None or str(record["type"]) not in {
            "PortfolioAnalysisReport",
            "PortfolioConstructionReport",
        }:
            return {
                "status": "FAIL",
                "artifact_id": artifact_id,
                "finding_codes": ["UNKNOWN_REPORT"],
            }
        object_hash = str(record["object_hash"])
        if not self.objects.verify(object_hash):
            findings.add("REPORT_OBJECT_UNAVAILABLE")
        for input_hash in record["input_hashes"]:
            if not self.objects.verify(str(input_hash)):
                findings.add("REPORT_INPUT_OBJECT_UNAVAILABLE")
        return {
            "status": "PASS" if not findings else "FAIL",
            "artifact_id": artifact_id,
            "object_hash": object_hash,
            "finding_codes": sorted(findings),
            "paper_ledger_write_allowed": False,
        }

    def _resolve_holdings(
        self,
        request: PortfolioAnalysisRequest,
    ) -> tuple[list[PortfolioHoldingInput], str | None, str | None]:
        if request.holdings:
            return request.holdings, None, None
        assert request.account_id is not None
        status = self.ledger.status(request.account_id)
        rows = [row for row in status["positions"] if int(row["qty_total"]) > 0]
        if not rows:
            return [], None, None
        cutoff = request.as_of
        holdings: list[PortfolioHoldingInput] = []
        try:
            resolved = [
                self.verifier.resolve_instrument(str(row["symbol"]), visible_at=cutoff)[0]
                for row in rows
            ]
        except PolicyError:
            if not self._live_current_allowed(request.live, request.as_of):
                raise
            self.reference.sync_instruments(live=True)
            cutoff = datetime.now(UTC)
            resolved = [
                self.verifier.resolve_instrument(str(row["symbol"]), visible_at=cutoff)[0]
                for row in rows
            ]
        market_by_symbol = {item.symbol: item.market for item in resolved}
        for row in rows:
            symbol = str(row["symbol"])
            market = market_by_symbol.get(symbol)
            if market is None:
                raise ValueError("paper position has no visible instrument identity")
            holdings.append(
                PortfolioHoldingInput(
                    company_id=symbol,
                    market=market,
                    weight=None,
                    created_at=request.as_of,
                )
            )
        snapshot_payload = {
            "schema_version": "portfolio-account-snapshot-v1",
            "account_id": request.account_id,
            "as_of": request.as_of.isoformat(),
            "balances_fen": status["balances_fen"],
            "positions": rows,
            "last_event_seq": status["last_event_seq"],
        }
        snapshot_id, snapshot_hash = self._freeze_input(
            "PortfolioAccountSnapshot",
            "portfolio-account-snapshot-v1",
            snapshot_payload,
        )
        return holdings, snapshot_id, snapshot_hash

    def _materialize_account_weights(
        self,
        request: PortfolioAnalysisRequest,
        holdings: list[PortfolioHoldingInput],
        histories: list[_History],
        *,
        cutoff: datetime,
    ) -> list[PortfolioHoldingInput]:
        if request.account_id is None:
            return holdings
        status = self.ledger.status(request.account_id)
        qty_by_symbol = {
            str(row["symbol"]): int(row["qty_total"])
            for row in status["positions"]
            if int(row["qty_total"]) > 0
        }
        price_by_symbol = {item.company_id: item.latest_close_fen for item in histories}
        values = {
            symbol: qty * price_by_symbol[symbol]
            for symbol, qty in qty_by_symbol.items()
            if symbol in price_by_symbol
        }
        cash = int(status["balances_fen"]["CASH"]) + int(status["balances_fen"]["FROZEN_CASH"])
        nav = cash + sum(values.values())
        if nav <= 0:
            raise ValueError("paper portfolio NAV is not positive")
        return [
            holding.model_copy(
                update={
                    "weight": values.get(holding.company_id, 0) / nav,
                    "created_at": cutoff,
                }
            )
            for holding in holdings
        ]

    def prepare_benchmark_capture(self, symbol: str, start: date, end: date) -> str:
        """Capture documented index levels for research; no stock OHLC or volume is inferred."""
        from astock.providers.tushare_structured import (
            TushareQueryRequest,
            TushareStructuredProvider,
        )

        if symbol not in {"H00300", "N00300"}:
            raise ValueError("unsupported return index")
        provider = TushareStructuredProvider(
            self.objects, self.state, project_root=self.reference.project_root,
        )
        try:
            directory = provider.query(TushareQueryRequest(
                endpoint="index_basic", params={"symbol": symbol, "market": "CSI"}, max_rows=8,
            ))
            matches = directory["rows"]
            if len(matches) != 1 or matches[0]["ts_code"] != symbol + ".CSI":
                raise ValueError("index directory did not establish unique benchmark identity")
            result = provider.query(TushareQueryRequest(
                endpoint="index_daily", params={"ts_code": matches[0]["ts_code"],
                                                "start_date": start.strftime("%Y%m%d"),
                                                "end_date": end.strftime("%Y%m%d")},
                fields=("close",),
            ))
            if len(result["rows"]) < 2:
                raise ValueError("index history did not return two observations")
            return str(result["artifact_id"])
        finally:
            provider.close()

    def _analysis_benchmark(
        self, request: PortfolioAnalysisRequest, cutoff: datetime, target: int,
    ) -> _History | None:
        symbol = request.benchmark_symbol
        captured = request.benchmark_capture_id
        if symbol in {"H00300", "N00300"}:
            if not captured and self._live_current_allowed(request.live, cutoff):
                end = cutoff.astimezone(_SHANGHAI).date()
                try:
                    captured = self.prepare_benchmark_capture(
                        symbol, end - timedelta(days=int(target * 1.7) + 35), end,
                    )
                    cutoff = datetime.now(UTC)
                except (ProviderError, OSError, ValueError):
                    captured = None
            if captured is not None:
                row = self.state.artifact_record(captured)
                if row is None or row["type"] != "TushareStructuredCapture":
                    raise ValueError("benchmark capture is unavailable")
                digest = str(row["object_hash"])
                if (captured != "TushareStructuredCapture:" + digest
                        or not self.objects.verify(digest)):
                    raise ValueError("benchmark capture content hash mismatch")
                payload = json.loads(self.objects.get_bytes(digest))
                identity = payload["request"]
                observed_at = datetime.fromisoformat(payload["available_to_system_at"])
                if (observed_at > cutoff or identity["endpoint"] != "index_daily"
                        or identity["params"].get("ts_code") != symbol + ".CSI"
                        or not self.objects.verify(payload["source_object_hash"])):
                    raise ValueError("benchmark capture identity or availability mismatch")
                levels = {}
                for item in payload["rows"]:
                    day = datetime.strptime(item["trade_date"], "%Y%m%d").date().isoformat()
                    if item["ts_code"] != symbol + ".CSI" or day in levels:
                        raise ValueError("ambiguous benchmark index date or identity")
                    levels[day] = float(item["close"])
                if levels:
                    return _History(
                        symbol, Market.INDEX, levels, int(round(levels[max(levels)] * 100)),
                        captured, digest, cutoff,
                    )
            symbol = "000300"
        try:
            return self._history(symbol, request.benchmark_market, as_of=cutoff,
                                 lookback_sessions=target,
                                 minimum_sessions=2, live=request.live, allow_live_capture=True,
                                 return_end=request.return_end_session)
        except (PolicyError, ProviderError, OSError, ValueError):
            return None

    def _history(
        self,
        company_id: str,
        market: Market,
        *,
        as_of: datetime,
        lookback_sessions: int,
        minimum_sessions: int,
        live: bool,
        allow_live_capture: bool,
        return_end: date | None = None,
        price_only: bool = False,
    ) -> _History:
        end = return_end or as_of.astimezone(_SHANGHAI).date()
        start = end - timedelta(days=max(120, int(lookback_sessions * 1.65) + 35))
        cutoff = as_of
        acquired_daily = False
        try:
            bars, release_id = self.verifier.visible_daily_history(
                market,
                company_id,
                visible_at=cutoff,
            )
        except PolicyError:
            if not allow_live_capture or not self._live_current_allowed(live, as_of):
                raise
            acquired_daily = True
            report = self.reference.sync_daily(company_id, market, start, end, live=True)
            if report.status is ReferenceCoverageStatus.FAILED or report.release_id is None:
                raise ValueError("live daily synchronization did not publish a release") from None
            cutoff = datetime.now(UTC)
            bars, release_id = self.verifier.visible_daily_history(
                market,
                company_id,
                visible_at=cutoff,
            )
        bars = [
            item
            for item in bars
            if start <= item.session_date <= end and item.available_to_system_at <= cutoff
        ]
        calendar = self.reference.official_calendar.config
        exchange = calendar.quote_exchange(market, company_id)
        expected = calendar.open_dates(exchange, start, end)
        target_days = set(expected[-(lookback_sessions + 1):]) if expected else set()
        missing_target = target_days - {item.session_date for item in bars}
        if (
            (len(bars) < lookback_sessions + 1 or missing_target)
            and not acquired_daily and allow_live_capture
            and self._live_current_allowed(live, as_of)
        ):
            report = self.reference.sync_daily(company_id, market, start, end, live=True)
            if report.release_id is not None:
                cutoff = datetime.now(UTC)
                bars, release_id = self.verifier.visible_daily_history(
                    market,
                    company_id,
                    visible_at=cutoff,
                )
                bars = [
                    item
                    for item in bars
                    if start <= item.session_date <= end and item.available_to_system_at <= cutoff
                ]
        if len(bars) < minimum_sessions + 1:
            raise ValueError("daily history has too few point-in-time observations")
        bars = sorted(bars, key=lambda item: item.session_date)[-(lookback_sessions + 1) :]
        if any(float(item.close) <= 0 for item in bars):
            raise ValueError("daily history contains a non-positive close")
        artifact_id = f"market-reference:{release_id}"
        artifact = self.state.artifact_record(artifact_id)
        if artifact is None:
            raise ValueError("daily reference release artifact is missing")
        object_hash = str(artifact["object_hash"])
        if not self.objects.verify(object_hash):
            raise ValueError("daily reference release object is unavailable")
        closes = {item.session_date.isoformat(): float(item.close) for item in bars}
        amounts = [float(item.amount) for item in bars if item.amount is not None]
        average_daily_amount_cny = float(np.mean(amounts)) if amounts else None
        research_closes = dict(closes)
        corporate_action_release_id: str | None = None
        corporate_action_release_hash: str | None = None
        research_warnings: set[str] = set()
        if market is not Market.INDEX and not price_only:
            research_closes, corporate_action_release_id, corporate_action_release_hash, cutoff = (
                self._gross_return_history(
                    company_id, market, closes, bars[0].session_date, bars[-1].session_date,
                    cutoff=cutoff,
                    acquire=allow_live_capture and self._live_current_allowed(live, as_of),
                )
            )
        observed_end = bars[-1].session_date
        calendar_end = end
        if end == as_of.astimezone(_SHANGHAI).date() and as_of.astimezone(_SHANGHAI).hour < 15:
            calendar_end -= timedelta(days=1)
        # The selected release can predate the evaluation. Preserve trailing unobserved sessions.
        session_dates = calendar.open_dates(exchange, bars[0].session_date,
                                            max(observed_end, calendar_end))
        if session_dates is None and market is not Market.INDEX:
            raise ValueError("exchange trading calendar unavailable for requested return history")
        return _History(
            trading_sessions=tuple(day.isoformat() for day in (session_dates or ())),
            company_id=company_id,
            market=market,
            closes_by_date=closes,
            latest_close_fen=int(round(float(bars[-1].close) * 100)),
            release_id=release_id,
            release_object_hash=object_hash,
            cutoff_at=cutoff,
            average_daily_amount_cny=average_daily_amount_cny,
            research_closes_by_date=research_closes,
            corporate_action_release_id=corporate_action_release_id,
            corporate_action_release_object_hash=corporate_action_release_hash,
            research_series_warning_codes=tuple(sorted(research_warnings)),
        )

    def _gross_return_history(
        self, company_id: str, market: Market, closes: dict[str, float], start: date, end: date,
        *, cutoff: datetime, acquire: bool,
    ) -> tuple[dict[str, float], str, str, datetime]:
        action_release = self.state.get_market_reference_release(
            ReferenceDatasetKind.CORPORATE_ACTION.value,
            f"{market.value}:{company_id}",
            as_of=cutoff,
        )
        if acquire:
            action_coverage = None
            if action_release is not None:
                digest = str(action_release["artifact_object_hash"])
                if self.objects.verify(digest):
                    action_coverage = DatasetReleaseManifest.model_validate_json(
                        self.objects.get_bytes(digest)
                    ).coverage
            if (action_coverage is None or action_coverage.requested_start is None
                    or action_coverage.requested_end is None
                    or action_coverage.requested_start > start
                    or action_coverage.requested_end < end):
                self.reference.sync_corporate_actions(
                    company_id, market, start, end, live=True,
                )
                cutoff = datetime.now(UTC)
                action_release = self.state.get_market_reference_release(
                    ReferenceDatasetKind.CORPORATE_ACTION.value, f"{market.value}:{company_id}",
                    as_of=cutoff,
                )
        if action_release is None:
            raise ValueError("corporate-action release unavailable for total-return risk")
        corporate_action_release_id = str(action_release["release_id"])
        corporate_action_release_hash = str(action_release["artifact_object_hash"])
        if not self.objects.verify(corporate_action_release_hash):
            raise ValueError("corporate-action release object is unavailable")
        manifest = DatasetReleaseManifest.model_validate_json(
            self.objects.get_bytes(corporate_action_release_hash)
        )
        coverage = manifest.coverage
        if (coverage.requested_start is None or coverage.requested_end is None
                or coverage.requested_start > start
                or coverage.requested_end < end):
            raise ValueError("corporate-action release does not cover observed return window")
        actions = self.verifier.corporate_actions(
            market, corporate_action_release_id, visible_at=cutoff,
        )
        if any(item.status is not CorporateActionStatus.TERMS_VERIFIED or item.ex_date is None
               for item in actions):
            raise ValueError("corporate-action release lacks verified effective terms")
        if any(start < item.ex_date <= end
               and item.ex_date.isoformat() not in closes for item in actions if item.ex_date):
            raise ValueError("corporate-action ex date has no verified trading close")
        total_return = build_total_return_research_series(closes, actions, as_of=cutoff)
        if total_return.warning_codes:
            raise ValueError("gross total-return series lacks verified terms")
        research_closes = total_return.closes_by_date
        return research_closes, corporate_action_release_id, corporate_action_release_hash, cutoff

    @staticmethod
    def _live_current_allowed(live: bool, as_of: datetime) -> bool:
        if not live:
            return False
        now = datetime.now(UTC)
        return abs(now - as_of.astimezone(UTC)) <= _CURRENT_LIVE_TOLERANCE

    @staticmethod
    def _align(
        histories: list[_History],
        benchmark: _History | None,
        *,
        lookback_sessions: int,
        minimum_sessions: int,
    ) -> _Aligned:
        return align_return_histories(
            [item.company_id for item in histories],
            [item.research_closes_by_date or item.closes_by_date for item in histories],
            (benchmark.research_closes_by_date or benchmark.closes_by_date) if benchmark else {},
            trading_sessions=tuple(sorted(set().union(*(h.trading_sessions for h in histories)))),
            lookback_sessions=lookback_sessions,
            minimum_sessions=minimum_sessions,
        )

    def _analysis_report(
        self,
        *,
        request: PortfolioAnalysisRequest,
        holdings: list[PortfolioHoldingInput],
        histories: list[_History],
        benchmark: _History | None,
        aligned: _Aligned,
        data_cutoff_at: datetime,
        source_ids: list[str],
        source_hashes: list[str],
    ) -> PortfolioAnalysisReport:
        weight_by_company = {item.company_id: float(item.weight or 0) for item in holdings}
        weights = np.array([weight_by_company[item.company_id] for item in histories], dtype=float)
        invested = float(weights.sum())
        if invested <= 0 or invested > 1.0000001:
            raise ValueError("portfolio invested weight must be within 0..1")
        stats = portfolio_risk_statistics(aligned, weights)
        assert aligned.all_asset_edges is not None and aligned.all_benchmark_edges is not None
        benchmark_returns = aligned.all_benchmark_edges
        contribution_fractions = stats.risk_contribution_fractions
        top_risk = (
            float(np.max(np.abs(contribution_fractions))) if len(contribution_fractions) else 0.0
        )
        industries: dict[str, float] = {}
        research_warning_codes = {
            code for history in histories for code in history.research_series_warning_codes
        }
        warnings: set[str] = set(research_warning_codes)
        if benchmark is None:
            warnings.add("BENCHMARK_UNAVAILABLE_OWN_RISK_PRESERVED")
        elif benchmark.company_id != request.benchmark_symbol:
            warnings.add("PRICE_INDEX_FALLBACK_TO_000300")
        if not aligned.path_complete:
            warnings.add("NONCONTIGUOUS_FULL_WINDOW_PATH_METRICS_UNAVAILABLE")
        if aligned.common_session_count < request.lookback_sessions:
            warnings.add("PRIMARY_RISK_WINDOW_BELOW_TARGET")
        if request.return_basis == "PRICE_ONLY":
            warnings.add("PRICE_ONLY_EXCLUDES_DISTRIBUTIONS")
        elif research_warning_codes:
            warnings.add("TOTAL_RETURN_RESEARCH_SERIES_PARTIAL")
        else:
            warnings.add("TOTAL_RETURN_RESEARCH_SERIES")
        for holding in holdings:
            tag = holding.industry_tag or "UNVERIFIED"
            industries[tag] = industries.get(tag, 0.0) + float(holding.weight or 0)
            if holding.industry_tag is None:
                warnings.add("INDUSTRY_EXPOSURE_NOT_FULLY_VERIFIED")
        if np.max(np.abs(aligned.asset_returns)) > 0.35:
            warnings.add("MATERIAL_PRICE_JUMP_REVIEW_CORPORATE_ACTION")
        hard: set[str] = set()
        if invested > float(self.committee_rules.max_total_exposure) + 1e-9:
            hard.add("MAX_TOTAL_EXPOSURE_BREACH")
        if max(weights) > float(self.committee_rules.max_single_position) + 1e-9:
            hard.add("MAX_SINGLE_POSITION_BREACH")
        verified_industries = {
            key: value for key, value in industries.items() if key != "UNVERIFIED"
        }
        if (
            verified_industries
            and max(verified_industries.values())
            > float(self.committee_rules.max_industry_exposure) + 1e-9
        ):
            hard.add("MAX_INDUSTRY_EXPOSURE_BREACH")
        if stats.max_abs_pair_correlation > float(self.committee_rules.max_abs_correlation) + 1e-9:
            hard.add("MAX_CORRELATION_BREACH")
        drawdown_limit = float(self.committee_rules.max_portfolio_drawdown)
        if stats.max_drawdown is not None and stats.max_drawdown > drawdown_limit + 1e-9:
            hard.add("MAX_DRAWDOWN_BREACH")
        metrics = PortfolioRiskMetrics(
            invested_weight=invested,
            cash_weight=max(0.0, 1.0 - invested),
            constant_weight_historical_annualized_return=stats.annualized_return,
            annualized_volatility=stats.annualized_volatility,
            annualized_downside_deviation=stats.annualized_downside_deviation,
            beta_to_benchmark=stats.beta_to_benchmark,
            annualized_tracking_error=stats.annualized_tracking_error,
            max_drawdown=stats.max_drawdown,
            historical_var_95=stats.historical_var_95,
            historical_cvar_95=stats.historical_cvar_95,
            historical_cdar_95=stats.historical_cdar_95,
            concentration_hhi=stats.concentration_hhi,
            effective_number_of_positions=stats.effective_number_of_positions,
            max_abs_pair_correlation=stats.max_abs_pair_correlation,
            top_risk_contribution_fraction=top_risk,
            industry_exposures=dict(sorted(industries.items())),
            created_at=request.as_of,
        )
        asset_metrics: list[PortfolioAssetRisk] = []
        for index, history in enumerate(histories):
            raw = aligned.all_asset_edges[:, index]
            series = raw[np.isfinite(raw)]
            asset_beta = benchmark_beta(raw, benchmark_returns)
            pair_corr = (
                float(np.max(np.abs(np.delete(aligned.correlation[index], index))))
                if len(histories) > 1
                else 0.0
            )
            holding = next(item for item in holdings if item.company_id == history.company_id)
            asset_metrics.append(
                PortfolioAssetRisk(
                    company_id=history.company_id,
                    market=history.market,
                    weight=float(weights[index]),
                    latest_close_fen=history.latest_close_fen,
                    observation_count=len(series),
                    beta_observation_count=int(
                        np.sum(np.isfinite(raw) & np.isfinite(benchmark_returns))
                    ),
                    annualized_volatility=float(np.std(series, ddof=1) * sqrt(_ANNUALIZATION)),
                    beta_to_benchmark=asset_beta,
                    risk_contribution_fraction=float(contribution_fractions[index]),
                    max_abs_pair_correlation=pair_corr,
                    industry_tag=holding.industry_tag,
                    daily_release_id=history.release_id,
                    daily_release_object_hash=history.release_object_hash,
                    created_at=request.as_of,
                )
            )
        version = "adjacent-open-sessions-ledoit-wolf-v2"
        versions = {
            "estimator": version, "return_basis": request.return_basis,
            "source_hashes": sorted(set(source_hashes)),
            "calendar_version": self.reference.official_calendar.config.schema_version,
            "benchmark": benchmark.company_id if benchmark else None,
        }
        windows = []
        for target in sorted({request.lookback_sessions, *request.comparison_windows}):
            try:
                sample = aligned if target == request.lookback_sessions else self._align(
                    histories, benchmark, lookback_sessions=target, minimum_sessions=2,
                )
            except ValueError:
                warnings.add(f"RISK_WINDOW_{target}_INSUFFICIENT_EDGES")
                continue
            windows.append(risk_window(sample, weights, target=target, input_versions=versions,
                                       downside_threshold=request.downside_threshold))
        stress_windows, stress_returns = self._stress_results(
            request, histories, benchmark, weights, stats.beta_to_benchmark, versions, warnings,
        )
        report_seed = {
            "request": request.model_dump(mode="json", exclude={"created_at"}),
            "cutoff": data_cutoff_at.isoformat(),
            "stress_windows": {key: w.window_input_hash for key, w in stress_windows.items()},
            "stress_returns": stress_returns,
            "source_hashes": sorted(set(source_hashes)),
            "windows": [item.window_input_hash for item in windows],
            "metrics": metrics.model_dump(mode="json", exclude={"created_at"}),
        }
        return PortfolioAnalysisReport(
            report_id="portfolio-analysis:" + content_hash(report_seed),
            portfolio_id=request.portfolio_id,
            as_of=request.as_of,
            data_cutoff_at=data_cutoff_at,
            status=PortfolioAnalysisStatus.READY,
            common_session_count=aligned.common_session_count,
            assets=sorted(asset_metrics, key=lambda item: item.company_id),
            metrics=metrics,
            estimator_version=version, risk_windows=windows, return_basis=request.return_basis,
            stress_windows=stress_windows, stress_portfolio_returns=stress_returns,
            requested_benchmark_symbol=request.benchmark_symbol,
            benchmark_symbol=benchmark.company_id if benchmark else None,
            benchmark_release_id=benchmark.release_id if benchmark else None,
            benchmark_release_object_hash=benchmark.release_object_hash if benchmark else None,
            warning_codes=sorted(warnings),
            hard_breach_codes=sorted(hard),
            source_artifact_ids=sorted(set(source_ids)),
            source_object_hashes=sorted(set(source_hashes)),
            created_at=request.as_of,
        )

    def _stress_results(
        self, request: PortfolioAnalysisRequest, histories: list[_History],
        benchmark: _History | None, weights: np.ndarray, beta: float | None,
        versions: dict[str, Any], warnings: set[str],
    ) -> tuple[dict[str, PortfolioRiskWindow], dict[str, float | None]]:
        stress_windows = {}
        stress_returns: dict[str, float | None] = {}
        policy = self.allocator_policy
        if request.comparison_windows:
            dates = sorted(set().union(*(h.trading_sessions for h in histories)))
            for start, end in policy.stress_periods:
                period = tuple(day for day in dates if start.isoformat() <= day <= end.isoformat())
                if len(period) < 3:
                    continue
                label = f"{start}/{end}"
                try:
                    sample = align_return_histories(
                        [h.company_id for h in histories],
                        [h.research_closes_by_date or h.closes_by_date for h in histories],
                        benchmark.closes_by_date if benchmark else {}, trading_sessions=period,
                        lookback_sessions=len(period)-1, minimum_sessions=2,
                    )
                except ValueError:
                    warnings.add(f"STRESS_WINDOW_{label}_INSUFFICIENT_EDGES")
                    continue
                stress_windows[label] = risk_window(
                    sample, weights, target=len(period)-1, input_versions=versions,
                    downside_threshold=request.downside_threshold,
                )
            if policy.market_return_shock is not None:
                label = f"LINEAR_BETA_MARKET_SHOCK_{policy.market_return_shock:g}"
                stress_returns[label] = (
                    beta * policy.market_return_shock
                    if beta is not None else None
                )
            if policy.largest_position_return_shock is not None:
                label = f"LARGEST_POSITION_SHOCK_{policy.largest_position_return_shock:g}"
                stress_returns[label] = float(weights.max()) * policy.largest_position_return_shock
        return stress_windows, stress_returns

    def _analysis_needs_info(
        self,
        request: PortfolioAnalysisRequest,
        request_artifact: str,
        request_hash: str,
        reasons: list[str],
        *,
        source_ids: list[str] | None = None,
        source_hashes: list[str] | None = None,
    ) -> PortfolioAnalysisReport:
        ids = sorted(set([request_artifact] + list(source_ids or [])))
        hashes = sorted(set([request_hash] + list(source_hashes or [])))
        report = PortfolioAnalysisReport(
            report_id="portfolio-analysis:"
            + content_hash(
                {"request_hash": request_hash, "reasons": sorted(set(reasons)), "sources": hashes}
            ),
            portfolio_id=request.portfolio_id,
            as_of=request.as_of,
            data_cutoff_at=request.as_of,
            status=PortfolioAnalysisStatus.NEEDS_INFO,
            common_session_count=0,
            assets=[],
            warning_codes=sorted(set(reasons)),
            hard_breach_codes=[],
            source_artifact_ids=ids,
            source_object_hashes=hashes,
            created_at=request.as_of,
        )
        self._persist_report(report, hashes, "portfolio-analysis")
        return report

    def _portfolio_candidate(
        self,
        artifact_id: str,
        as_of: datetime,
    ) -> tuple[ClassifiedTradeProtocol, TradingClassificationRelease, str, str]:
        record = self.state.artifact_record(artifact_id)
        if record is None or str(record["type"]) != "ClassifiedTradeProtocol":
            raise ValueError("portfolio candidate requires ClassifiedTradeProtocol")
        protocol_hash = str(record["object_hash"])
        if not self.objects.verify(protocol_hash):
            raise ValueError("classified protocol object is unavailable")
        protocol = ClassifiedTradeProtocol.model_validate_json(
            self.objects.get_bytes(protocol_hash)
        )
        if (
            protocol.final_outcome is not TradeProtocolOutcome.APPROVE_SIMULATION
            or not protocol.paper_simulation_allowed
            or protocol.blocking_codes
        ):
            raise ValueError("portfolio candidate is not simulation-approved")
        if protocol.as_of != as_of:
            raise ValueError("portfolio candidates must share the exact construction as_of")
        for parent_id, parent_type, expected_hash in (
            (
                protocol.decision_pack_artifact_id,
                "DecisionPack",
                protocol.decision_pack_object_hash,
            ),
            (
                protocol.committee_protocol_artifact_id,
                "TradeProtocol",
                protocol.committee_protocol_object_hash,
            ),
        ):
            parent = self.state.artifact_record(parent_id)
            if parent is None or str(parent["type"]) != parent_type:
                raise ValueError("portfolio candidate parent lineage is unavailable")
            parent_hash = str(parent["object_hash"])
            if parent_hash != expected_hash or not self.objects.verify(parent_hash):
                raise ValueError("portfolio candidate parent lineage drift")
        classification_record = self.state.artifact_record(
            protocol.trading_classification_artifact_id
        )
        if (
            classification_record is None
            or str(classification_record["type"]) != "TradingClassificationRelease"
        ):
            raise ValueError("portfolio candidate classification is unavailable")
        classification_hash = str(classification_record["object_hash"])
        if (
            classification_hash != protocol.trading_classification_object_hash
            or not self.objects.verify(classification_hash)
        ):
            raise ValueError("portfolio candidate classification lineage drift")
        classification = TradingClassificationRelease.model_validate_json(
            self.objects.get_bytes(classification_hash)
        )
        if (
            classification.company_id != protocol.company_id
            or classification.as_of != protocol.as_of
            or classification.classification.board != protocol.board
            or classification.classification.risk_status != protocol.risk_status
            or classification.special_regime is not protocol.special_regime
            or classification.price_limit_regime is not protocol.price_limit_regime
            or classification.price_limit_rate_bps != protocol.price_limit_rate_bps
        ):
            raise ValueError("portfolio candidate classification projection drift")
        if not (classification.effective_from <= as_of <= classification.valid_until):
            raise ValueError("portfolio candidate classification is outside its validity")
        return protocol, classification, protocol_hash, classification_hash

    def _proposals(
        self,
        aligned: _Aligned,
        groups: dict[str, str],
        target: float,
        *,
        assumptions: PortfolioAllocationConstraints | None = None,
        return_basis: ReturnBasis = "PRICE_ONLY",
    ) -> list[PortfolioAllocationProposal]:
        specified = assumptions is not None
        constraints = assumptions or PortfolioAllocationConstraints()
        company_ids = aligned.company_ids
        for mapping in (
            constraints.current_weights, constraints.can_buy, constraints.can_sell,
            constraints.one_way_costs, constraints.additional_groups,
        ):
            if set(mapping) - set(company_ids):
                raise ValueError("allocation contains holdings outside the admitted universe")
        if constraints.one_way_costs and set(constraints.one_way_costs) != set(company_ids):
            raise ValueError(
                "allocation requires complete one-way costs or explicitly excludes all costs"
            )
        memberships = tuple(
            tuple(sorted({groups[key], *constraints.additional_groups.get(key, [])}))
            for key in company_ids
        )
        caps = dict(constraints.group_caps)
        for group in groups.values():
            caps[group] = min(
                caps.get(group, 1.0), float(self.committee_rules.max_industry_exposure),
            )
        context = AllocationContext(
            aligned=aligned,
            current_weights=tuple(constraints.current_weights.get(key, 0.0) for key in company_ids),
            groups=memberships, group_caps=caps, target_exposure=target,
            max_single=float(self.committee_rules.max_single_position),
            can_buy=tuple(constraints.can_buy.get(key, True) for key in company_ids),
            can_sell=tuple(constraints.can_sell.get(key, True) for key in company_ids),
            one_way_costs=tuple(constraints.one_way_costs.get(key, 0.0) for key in company_ids),
            min_cash=constraints.min_cash, max_turnover=constraints.max_turnover,
            return_basis=return_basis,
        )
        proposals: list[PortfolioAllocationProposal] = []
        for method in self.allocator_policy.enabled_methods:
            plugin = self.allocator_registry.get(method)
            allocation = self.allocator_registry.allocate(method, context)
            if not allocation.weights:
                raise ValueError("portfolio allocation constraints have no feasible solution")
            weights = dict(zip(company_ids, allocation.weights, strict=True))
            binding = set(allocation.binding_codes)
            vector = np.array(allocation.weights, dtype=float)
            invested = float(vector.sum())
            normalized = vector / invested if invested > 0 else vector
            hhi = float(np.sum(normalized**2)) if invested > 0 else 0.0
            group_weights: dict[str, float] = {}
            for company_id, names in zip(company_ids, memberships, strict=True):
                for group in names:
                    group_weights[group] = group_weights.get(group, 0.0) + weights[company_id]
            proposals.append(
                PortfolioAllocationProposal(
                    method=method,
                    weights=dict(sorted((key, float(value)) for key, value in weights.items())),
                    cash_weight=float(allocation.cash_after_cost or 0.0),
                    ex_ante_annualized_volatility=sqrt(
                        max(float(vector @ aligned.covariance @ vector), 0.0) * _ANNUALIZATION
                    ),
                    concentration_hhi=hhi,
                    max_single_weight=max(weights.values(), default=0.0),
                    max_group_weight=max(group_weights.values(), default=0.0),
                    binding_constraint_codes=sorted(binding),
                    model_risk_codes=sorted(
                        {*plugin.model_risk_codes, *allocation.reason_codes,
                         "RISK_GROUP_IS_CALLER_SUPPLIED",
                         "CALLER_SUPPLIED_HOLDING_ASSUMPTIONS"
                         if specified else "FRESH_PORTFOLIO_ASSUMPTION",
                         "IMPLEMENTATION_COSTS_EXCLUDED"
                         if not constraints.one_way_costs else "ONE_OFF_COST_ESTIMATE",
                         "RETURN_VINTAGE_AND_ACTION_COVERAGE_NOT_PROVEN"}
                    ),
                    allocator_contract_version=context.schema_version,
                    solver_status=allocation.status,
                    optimality_claim=allocation.optimality_claim,
                    constraint_tolerance=context.tolerance,
                    one_off_cost_fraction=float(allocation.one_off_cost_fraction or 0.0),
                    turnover_sum_abs_weights=allocation.turnover,
                    target_exposure_deviation=allocation.target_deviation,
                    return_basis=context.return_basis,
                )
            )
        return proposals

    def _constrain_scores(
        self,
        company_ids: list[str],
        raw_scores: np.ndarray,
        groups: dict[str, str],
        *,
        target: float,
    ) -> tuple[dict[str, float], set[str]]:
        return constrain_scores(
            company_ids,
            raw_scores,
            groups,
            target=target,
            max_single=float(self.committee_rules.max_single_position),
            max_group=float(self.committee_rules.max_industry_exposure),
        )

    @staticmethod
    def _minimum_variance_weights(covariance: np.ndarray) -> np.ndarray:
        return minimum_variance_weights(covariance)

    @staticmethod
    def _hierarchical_weights(aligned: _Aligned) -> np.ndarray:
        return hierarchical_risk_weights(aligned)

    def _freeze_input(
        self,
        artifact_type: str,
        schema_version: str,
        payload: dict[str, Any],
    ) -> tuple[str, str]:
        object_ref = self.objects.put_json(payload)
        identity = sha256_bytes(canonical_json_bytes(payload))
        artifact_id = f"{artifact_type}:{identity}"
        existing = self.state.artifact_record(artifact_id)
        if existing is not None:
            if (
                str(existing["type"]) != artifact_type
                or str(existing["object_hash"]) != object_ref.sha256
            ):
                raise ValueError(f"{artifact_type} identity collision")
            return artifact_id, object_ref.sha256
        self.state.register_artifact(
            artifact_id=artifact_id,
            artifact_type=artifact_type,
            schema_version=schema_version,
            object_hash=object_ref.sha256,
            input_hashes=[],
        )
        return artifact_id, object_ref.sha256

    def _persist_report(
        self,
        report: PortfolioAnalysisReport | PortfolioConstructionReport,
        input_hashes: list[str],
        checkpoint_scope: str,
    ) -> str:
        payload = report.model_dump(mode="json")
        object_ref = self.objects.put_json(payload)
        artifact_type = type(report).__name__
        artifact_id = f"{artifact_type}:{report.report_id}"
        existing = self.state.artifact_record(artifact_id)
        inputs = sorted(set(input_hashes))
        if existing is not None:
            if (
                str(existing["type"]) != artifact_type
                or str(existing["object_hash"]) != object_ref.sha256
                or sorted(existing["input_hashes"]) != inputs
            ):
                raise ValueError("portfolio report identity collision")
        else:
            self.state.register_artifact(
                artifact_id=artifact_id,
                artifact_type=artifact_type,
                schema_version=report.schema_version,
                object_hash=object_ref.sha256,
                input_hashes=inputs,
            )
        self.state.set_checkpoint(
            scope_type=checkpoint_scope,
            scope_key=report.portfolio_id,
            cursor={"artifact_id": artifact_id, "report_id": report.report_id},
            status=report.status.value,
            object_hash=object_ref.sha256,
        )
        return artifact_id

    @staticmethod
    def _reason_code(exc: Exception) -> str:
        message = str(exc).casefold()
        if "unknown paper account" in message:
            return "PORTFOLIO_ACCOUNT_REQUIRED"
        if "corporate-action" in message or "total-return" in message or "price jump" in message:
            return "PORTFOLIO_CORPORATE_ACTION_REVIEW_REQUIRED"
        if "daily" in message or "session" in message or "reference" in message:
            return "PORTFOLIO_MARKET_HISTORY_REQUIRED"
        if "classified" in message or "classification" in message:
            return "PORTFOLIO_CANDIDATE_RESEARCH_NOT_CURRENT"
        if "instrument" in message or "market" in message:
            return "PORTFOLIO_INSTRUMENT_IDENTITY_REQUIRED"
        if "nav" in message or "weight" in message:
            return "PORTFOLIO_WEIGHT_STATE_INVALID"
        return "PORTFOLIO_ANALYSIS_NEEDS_INFO"


__all__ = ["PortfolioService"]
