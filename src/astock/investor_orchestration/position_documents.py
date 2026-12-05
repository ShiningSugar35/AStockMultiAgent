"""Recoverable human-readable projections, never an economic ledger."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from astock.core.atomic import atomic_write_text
from astock.core.errors import StorageError
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.investor_orchestration.canonical_state import aware_time, normalized_instrument
from astock.investor_orchestration.models import InvestorSessionPreflightReceipt
from astock.investor_orchestration.position_document_view import (
    DIRECTIONS,
    governance_and_valuation,
    render_active,
    research_controls,
    short,
)
from astock.investor_orchestration.run_ownership import (
    ScheduledRunInProgress,
    schedule_run_ownership,
)
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.investor_orchestration.subjects import ResearchSubjectRegistryService
from astock.investor_orchestration.utils import content_hash


@lru_cache(maxsize=32)
def _verified_object(path: Path, artifact_id: str, object_hash: str) -> None:
    """Replay a sealed generation once per process and retain only its identity."""
    from astock.investor_orchestration.full_research import FullResearchRecommendationService

    service = FullResearchRecommendationService(InvestorOrchestrationStore(path))
    receipt, _ = service.load_and_replay(artifact_id)
    if receipt.receipt_id != artifact_id:
        raise ValueError("registered receipt identity mismatch")


def _research_content(research: dict[str, Any]) -> dict[str, Any]:
    clocks = {"as_of", "knowledge_as_of", "receipt_id", "holding_revision", "holding_review_hash"}
    return {k: v for k, v in research.items() if k not in clocks}


class PositionDocumentProjector:
    """Optional, bounded document I/O over already-certified account snapshots.

    The local state is a reconstructable projection cache. Unknown source coverage
    never means liquidation. A write-ahead document bundle and the existing OS
    ownership helper protect interrupted/concurrent activations without holding a
    database write transaction or adding an economic state store.
    """

    def __init__(self, project_root: Path, subjects: ResearchSubjectRegistryService) -> None:
        self.root = project_root / "user_state" / "position_tracking"
        self.subjects = subjects
        self._research_snapshot_cache: dict[tuple[str, ...], dict[str, object]] = {}

    def update(self, preflight: InvestorSessionPreflightReceipt) -> dict[str, object]:
        self.root.mkdir(parents=True, exist_ok=True)
        state_path = self.root / ".projection.json"
        try:
            with schedule_run_ownership(state_path, "position-documents", "current"):
                return self._update_locked(preflight)
        except ScheduledRunInProgress:
            return {"changed": False, "deferred": True, "reason": "DOCUMENT_UPDATE_IN_PROGRESS"}

    def _update_locked(self, preflight: InvestorSessionPreflightReceipt) -> dict[str, object]:
        self._recover_pending()
        state_path = self.root / ".projection.json"
        previous = self._load(state_path)
        previous_at = previous.get("as_of")
        if isinstance(previous_at, str) and datetime.fromisoformat(previous_at) > preflight.as_of:
            return {"changed": False, "deferred": True, "reason": "OLDER_OBSERVATION"}
        from astock.investor_orchestration.position_trade_history import (
            apply_trade_history,
            position_trade_history,
        )

        self._research_snapshot_cache.clear()
        active = self._active(preflight, previous)
        store = getattr(self.subjects, "store", None)
        history_available = True
        try:
            histories = position_trade_history(store, as_of=preflight.as_of) if store else {}
        except (OSError, ValueError, sqlite3.Error, StorageError):
            histories = {}
            history_available = False
        active, closed = apply_trade_history(
            active,
            previous,
            histories,
            as_of=preflight.as_of,
            checked_accounts={
                (lane.lane.value, account)
                for lane in (preflight.context.actual, preflight.context.paper)
                if lane.audit_status == "PASS"
                for account in lane.account_ids
            },
            entry_snapshot=lambda instrument, price, snapshot_at, price_kind: self._entry_snapshot(
                instrument,
                preflight,
                observed_price=price,
                snapshot_at=snapshot_at,
                price_kind=price_kind,
            ),
        )
        self._enrich_active(active, previous.get("active", {}), preflight)
        watch = [
            {
                "instrument_id": event.instrument_id,
                "reason": event.reason,
                "since": event.available_at.isoformat(),
            }
            for event in self.subjects.current_watchlist(as_of=preflight.as_of)
        ]
        watch.sort(key=lambda item: (str(item["instrument_id"]), str(item["since"])))
        plan_text = self._monitor_plan_text(preflight, active)
        fingerprint = content_hash(
            {
                "active": self._material(active),
                "watch": watch,
                "monitor_plan": plan_text,
                "closed": closed,
            }
        )
        state = previous if previous.get("fingerprint") == fingerprint else {
            "version": 2, "fingerprint": fingerprint, "active": active, "watch": watch,
            "closed": closed, "as_of": preflight.as_of.isoformat(), "monitor_plan": plan_text,
        }

        def publish():
            if state is previous:
                self._publish(previous)
            else:
                self._commit(state)
            return {"changed": state is not previous, "fingerprint": fingerprint}

        if store is None or not isinstance(store, InvestorOrchestrationStore):
            return publish()
        from astock.investor_orchestration.canonical_state import CanonicalStateProjectionReader

        with store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not history_available or (
                CanonicalStateProjectionReader(store).revision_vector()["actual"]
                != preflight.context.actual.source_revision
            ):
                return {"changed": False, "deferred": True, "reason": "ACCOUNT_HISTORY_NOT_CURRENT"}
            published = publish()
            for account in preflight.context.actual.account_ids:
                connection.execute(
                    "INSERT INTO external_account_projection_watermark "
                    "SELECT ?, 'position_documents',COALESCE(MAX(commit_seq),0),? "
                    "FROM external_account_commit WHERE account_id=? "
                    "ON CONFLICT(account_id,projection) DO UPDATE SET "
                    "applied_seq=excluded.applied_seq,as_of=excluded.as_of",
                    (account, preflight.as_of.isoformat(), account),
                )
            return published

    @staticmethod
    def _material(active: dict[str, Any]) -> dict[str, Any]:
        return {
            key: {
                name: value
                for name, value in item.items()
                if name not in {"source_revision", "last_seen_at"}
            }
            for key, item in active.items()
        }

    def _active(
        self, preflight: InvestorSessionPreflightReceipt, previous: dict[str, Any]
    ) -> dict[str, Any]:
        old = previous.get("active", {})
        result: dict[str, Any] = {}
        for lane in (preflight.context.actual, preflight.context.paper):
            prior_lane = {
                key: value for key, value in old.items() if value["lane"] == lane.lane.value
            }
            if lane.audit_status != "PASS":
                for key, value in prior_lane.items():
                    result[key] = {**value, "coverage": "UNAVAILABLE"}
                continue
            # A missing account identity is not proof its positions were sold.
            for key, value in prior_lane.items():
                if value["account_id"] not in lane.account_ids:
                    result[key] = {**value, "coverage": "UNAVAILABLE"}
            for item in lane.positions:
                if not item.quantity.is_finite() or item.quantity <= 0:
                    raise ValueError("position projection requires a finite positive quantity")
                key = f"{item.lane.value}:{item.account_id}:{item.instrument_id}"
                prior = old.get(key, {})
                events = {
                    event.event_id: {
                        "summary": event.summary,
                        "available_at": event.available_at.isoformat(),
                    }
                    for event in preflight.context.material_events
                    if event.available_at <= preflight.as_of
                    and event.instrument_id in {None, item.instrument_id}
                }
                known_events = {**prior.get("current_events", {}), **events}
                known_events = dict(
                    sorted(
                        known_events.items(), key=lambda pair: (pair[1]["available_at"], pair[0])
                    )[-16:]
                )
                value = item.market_value
                if value is not None and not value.is_finite():
                    raise ValueError("position valuation must be finite")
                cost = str(item.average_cost) if item.average_cost is not None else None
                observed_price = str(value / item.quantity) if value is not None else None
                result[key] = {
                    "lane": item.lane.value,
                    "account_id": item.account_id,
                    "instrument_id": item.instrument_id,
                    "quantity": str(item.quantity),
                    "average_cost": cost,
                    "cost_status": item.cost_status,
                    "market_value": str(value) if value is not None else None,
                    "price_from_valuation": observed_price,
                    "first_seen_at": prior.get("first_seen_at", preflight.as_of.isoformat()),
                    # Historical compatibility: entry_price was a cost anchor,
                    # not an observed market quote. Label it truthfully below.
                    "entry_price": prior.get("entry_price", cost),
                    "entry_snapshot": prior.get("entry_snapshot")
                    or self._entry_snapshot(
                        item.instrument_id,
                        preflight,
                        observed_price=observed_price,
                    ),
                    "current_market_regime": (
                        preflight.regime.state.value
                        if preflight.regime.available and preflight.regime.state
                        else prior.get("current_market_regime")
                    ),
                    "current_events": known_events,
                    "coverage": "CHECKED",
                    "source_revision": item.source_revision,
                }
        return result

    def _enrich_active(
        self, active: dict[str, Any], prior: dict[str, Any],
        preflight: InvestorSessionPreflightReceipt,
    ) -> None:
        store = getattr(self.subjects, "store", None)
        account_counts = Counter(
            (v["lane"], normalized_instrument(v["instrument_id"])) for v in active.values()
        )
        technicals = {}
        if store and active:
            from astock.investor_orchestration.scheduled_technicals import latest_holding_technicals

            holdings: dict[tuple[str, str], datetime] = {}
            for item in active.values():
                if item["coverage"] == "CHECKED":
                    instrument = normalized_instrument(item["instrument_id"])
                    scope = (f"{item['lane']}_HOLDING", instrument)
                    start = aware_time(item.get("entry_trade_time") or item["first_seen_at"])
                    holdings[scope] = min(start, holdings.get(scope, start))
            technicals = latest_holding_technicals(store, as_of=preflight.as_of, holdings=holdings)
        for key, item in active.items():
            if item["coverage"] != "CHECKED":
                continue
            previous = prior.get(key, {})
            if previous.get("trade_episode_id") not in {None, item.get("trade_episode_id")}:
                previous = {}
            if previous.get("display_name"):
                item["display_name"] = previous["display_name"]
            start = aware_time(item.get("entry_trade_time") or item["first_seen_at"])
            item["current_events"] = {
                event_id: event for event_id, event in item["current_events"].items()
                if aware_time(event["available_at"]) >= start
            }
            account = item["account_id"]
            lane = item["lane"]
            research = self._formal_research_snapshot(
                item["instrument_id"], preflight.as_of, account=account, lane=lane,
                start=start,
            )
            old_research = previous.get("current_research") or {}
            if _research_content(research) == _research_content(old_research):
                research = old_research
            item["current_research"] = research
            self._freeze_baseline(item, previous, start, preflight.as_of, research)
            changes = list(previous.get("conclusion_changes", []))
            old_core = (old_research.get("investment_thesis"), old_research.get("triggers"))
            new_core = (research.get("investment_thesis"), research.get("triggers"))
            if old_research and research and new_core != old_core:
                changes.append({
                    "at": research.get("knowledge_as_of") or research["as_of"],
                    "direction": "核心逻辑调整", "reason": short(new_core[0] or new_core[1]),
                })
            if store:
                domain = f"{item['lane']}_HOLDING"
                instrument = normalized_instrument(item["instrument_id"])
                with store.connect() as conn:
                    self._research_updates(
                        conn, item, previous, domain, instrument, start, preflight.as_of, changes,
                        unique_owner=account_counts[(item["lane"], instrument)] == 1,
                    )
                    self._calendar(conn, item, instrument, preflight.as_of)
                self._technical_view(
                    item, technicals.get((domain, instrument), {}), start, preflight.as_of
                )
            item["conclusion_changes"] = sorted(
                {content_hash(row): row for row in changes}.values(),
                key=lambda row: aware_time(row["at"]),
            )[-16:]
        self._account_values(active, preflight)

    def _freeze_baseline(self, item, prior, start, as_of, research) -> None:
        scope = (item["account_id"], item["lane"])
        previous = prior.get("research_baseline")
        if previous and tuple(prior.get("baseline_scope", ())) == scope:
            item["research_baseline"] = previous
            item["baseline_kind"] = prior["baseline_kind"]
            item["baseline_scope"] = list(scope)
            return
        anchor = item["entry_snapshot"]
        anchor.pop("formal_research", None)
        entry_research = self._formal_research_snapshot(
            item["instrument_id"], start, account=scope[0], lane=scope[1],
            recommended_only=True,
        )
        if entry_research and (
            entry_research.get("recommended") or not item.get("entry_trade_time")
        ):
            anchor["formal_research"] = entry_research
            anchor["research_status"] = "RESEARCHED"
        if entry_research.get("recommended"):
            baseline, kind = entry_research, "RECOMMENDATION"
        elif research:
            baseline = self._formal_research_snapshot(
                item["instrument_id"], as_of, account=scope[0], lane=scope[1], start=start,
                first=True,
            )
            kind = "FIRST_ASSESSMENT"
        else:
            return
        if baseline:
            item.update(research_baseline=baseline, baseline_kind=kind, baseline_scope=list(scope))

    @staticmethod
    def _research_updates(
        conn, item, prior, domain, instrument, start, as_of, changes, *, unique_owner: bool
    ) -> None:
        # rowid advances only for committed runs. Later activations read just new digests.
        # Markdown and the projection cache never grant an account or publication write.
        market, _, symbol = instrument.partition(":")
        cursor = prior.get("review_cursor", 0)
        updates = dict(prior.get("dimension_updates", {}))
        sources = dict(prior.get("dimension_sources", {}))
        direction = prior.get("baseline_direction")
        conditions = prior.get("decision_conditions") or []
        catalyst = prior.get("catalyst_note")
        rows = conn.execute(
            "SELECT r.rowid AS cursor,d.payload_json,p.payload_json AS preflight "
            "FROM scheduled_research_runs r "
            "JOIN material_change_digests d ON r.run_id=d.run_id "
            "LEFT JOIN investor_request_receipts p "
            "ON p.receipt_id=json_extract(r.payload_json,'$.preflight_receipt_id') "
            "WHERE r.rowid>? AND r.outcome='MATERIAL_CHANGE' "
            "AND d.domain=? AND d.instrument_id IN (?,?) "
            "AND julianday(d.as_of) BETWEEN julianday(?) AND julianday(?) "
            "AND julianday(r.completed_at)<=julianday(?) "
            "AND d.digest_id IN (SELECT value FROM json_each(r.payload_json,'$.digest_ids')) "
            "ORDER BY r.rowid,d.digest_id",
            (cursor, domain, instrument, f"{symbol}.{market}", start.isoformat(), as_of.isoformat(),
             as_of.isoformat()),
        )
        for row in rows:
            cursor = row["cursor"]
            if row["preflight"]:
                side = json.loads(row["preflight"])["context"][item["lane"].lower()]
                owners = {p["account_id"] for p in side["positions"]
                          if Decimal(str(p["quantity"])) > 0
                          and normalized_instrument(p["instrument_id"]) == instrument}
                if owners != {item["account_id"]}:
                    continue
            elif not unique_owner:
                continue
            digest = json.loads(row["payload_json"])
            evidence = digest.get("source_artifact_ids")
            if not evidence:
                continue
            for field, value in (digest.get("dimension_updates") or {}).items():
                if field == "catalysts":
                    catalyst = {"at": digest["as_of"], "text": short(value)}
                else:
                    updates[field] = short(value)
                    sources[field] = evidence[:4]
            new_direction = digest.get("baseline_direction") or direction
            new_conditions = digest.get("action_conditions") or conditions
            if new_direction != direction or new_conditions != conditions:
                if new_direction != "UNCHANGED" or direction or new_conditions != conditions:
                    changes.append({
                        "at": digest["as_of"],
                        "direction": DIRECTIONS.get(new_direction, "触发条件调整"),
                        "reason": short(digest["change_summary"], 160),
                    })
                    del changes[:-16]
                direction, conditions = new_direction, new_conditions
        if cursor:
            item["review_cursor"] = cursor
        if direction:
            item["baseline_direction"] = direction
        if conditions:
            item["decision_conditions"] = conditions
        if catalyst and as_of - aware_time(catalyst["at"]) <= timedelta(days=7):
            item["catalyst_note"] = catalyst
        item["dimension_updates"] = updates
        item["dimension_sources"] = sources

    @staticmethod
    def _calendar(conn, item, instrument, as_of) -> None:
        market, _, symbol = instrument.partition(":")
        cutoff = as_of.isoformat()
        target = conn.execute(
            "SELECT company_id,display_name FROM continuous_monitor_target WHERE market=? "
            "AND symbol=? AND julianday(updated_at)<=julianday(?)", (market, symbol, cutoff)
        ).fetchone()
        if target:
            item.setdefault("display_name", target["display_name"])
        company = target["company_id"] if target else instrument
        rows = conn.execute(
            "SELECT * FROM (SELECT c.catalyst_type,c.expected_from,c.expected_to,"
            "coalesce((SELECT m.evaluated_status FROM catalyst_monitor_index m "
            "WHERE m.catalyst_id=c.catalyst_id AND julianday(m.as_of)<=julianday(?) "
            "ORDER BY julianday(m.as_of) DESC,m.monitor_id DESC LIMIT 1),c.status) status "
            "FROM catalyst_registry_index c WHERE c.company_id IN (?,?) "
            "AND julianday(c.created_at)<=julianday(?)) "
            "WHERE (status='EXPECTED' AND julianday(expected_to)>=julianday(?)) "
            "OR (status='CONFIRMED' AND julianday(expected_to) BETWEEN "
            "julianday(?) AND julianday(?)) ORDER BY julianday(expected_from),"
            "catalyst_type LIMIT 16",
            (cutoff, company, instrument, cutoff, cutoff,
             (as_of - timedelta(days=7)).isoformat(), cutoff),
        ).fetchall()
        item["calendar"] = [
            f"{short(row['catalyst_type'], 90)} {row['expected_from'][:10]} "
            f"至 {row['expected_to'][:10]}"
            + ("（已落地）" if row["status"] == "CONFIRMED" else "（预计）")
            for row in rows
        ]

    @staticmethod
    def _technical_view(item, periods, start, as_of) -> None:
        summaries = []
        quotes = []
        for period, label in (("1d", "日线"), ("60m", "60分钟")):
            summary = periods.get(period) or {}
            observed = summary.get("observed_at")
            status = summary.get("status")
            if not observed or not start <= aware_time(observed) <= as_of or status == "STALE":
                if periods:
                    summaries.append(f"{label}：本周期缺少已核实行情。")
                continue
            if status not in {"AVAILABLE", "INSUFFICIENT_HISTORY"}:
                continue
            price = summary.get("close")
            source = short(summary.get("source"), 48)
            if summary.get("adjustment") == "NONE" and price is not None:
                quotes.append((aware_time(observed), Decimal(str(price))))
            parts = [f"{label}（{observed}，{source}），收盘 {price} 元"]
            if status == "INSUFFICIENT_HISTORY":
                parts.append("样本不足，趋势待核实")
            else:
                for key, title in (("support", "支撑"), ("resistance", "阻力"),
                                   ("volume_ratio", "量比")):
                    if summary.get(key) is not None:
                        parts.append(f"{title} {summary[key]}")
                for key, title in (("return_over_window", "区间涨跌"),
                                   ("return_volatility_per_bar", "每根收益波动")):
                    if summary.get(key) is not None:
                        parts.append(f"{title} {Decimal(str(summary[key])):.2%}")
            summaries.append("，".join(parts))
        if summaries:
            item["technical_summary"] = summaries
        if quotes and item.get("market_value") is None:
            observed, price = max(quotes, key=lambda quote: quote[0])
            shanghai = ZoneInfo("Asia/Shanghai")
            if observed.astimezone(shanghai).date() < as_of.astimezone(shanghai).date():
                item["previous_close"] = {"price": str(price), "at": observed.isoformat()}
                return
            item["market_value"] = str(price * Decimal(item["quantity"]))
            item["price_from_valuation"] = str(price)
            item["valuation_as_of"] = observed.isoformat()

    @staticmethod
    def _account_values(active, preflight) -> None:
        by_account: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for item in active.values():
            by_account.setdefault((item["lane"], item["account_id"]), []).append(item)
        for lane in (preflight.context.actual, preflight.context.paper):
            for account in lane.account_ids:
                items = by_account.get((lane.lane.value, account), [])
                cash = lane.cash_by_account.get(account)
                nav = None
                if cash is not None and all(item.get("market_value") is not None for item in items):
                    if not lane.frozen_cash or len(lane.account_ids) == 1:
                        holdings = sum(Decimal(item["market_value"]) for item in items)
                        nav = cash + (lane.frozen_cash or 0) + holdings
                for item in items:
                    value = item.get("market_value")
                    if value is None:
                        continue
                    if nav and nav > 0:
                        item["weight"] = f"{Decimal(value) / nav:.2%}"
                    if item.get("cost_status") == "EXACT" and item.get("average_cost") is not None:
                        cost = Decimal(item["quantity"]) * Decimal(item["average_cost"])
                        pnl = Decimal(value) - cost
                        item["unrealized_pnl"] = f"{pnl:.2f} 元"

    def _monitor_plan_text(
        self, preflight: InvestorSessionPreflightReceipt, active: dict[str, Any]
    ) -> str:
        from astock.investor_orchestration.proactive_monitoring import ProactiveMonitorPlanner

        config_path = (
            Path(__file__).resolve().parents[3] / "configs/scheduled_investor_tracking_v1.yaml"
        )
        try:
            planner = ProactiveMonitorPlanner(self.subjects, config_path)
            plan = planner.plan(
                preflight,
                retained_subjects=tuple(item["instrument_id"] for item in active.values()),
            )
            if plan is None:
                return "# 主动跟踪计划\n\n当前没有需要跟踪的持仓或正式观察标的。"
            return (
                "# 主动跟踪计划\n\n跟踪对象："
                + "、".join(plan.subjects)
                + "。\n\n建议窗口："
                + "、".join(plan.windows)
                + "。\n\n"
                + plan.prompt
                + "\n\n单次检查分批进行，不会因批次上限遗漏持仓。"
                + "\n\n本页只记录跟踪安排；任务是否启用及实际运行结果，以单独核验记录为准。"
            )
        except (OSError, UnicodeError, ValueError, KeyError, TypeError):
            return "# 主动跟踪计划\n\n本次未能更新跟踪安排；保留既有持仓，后续激活时重试。"

    def _entry_snapshot(
        self,
        instrument_id: str,
        preflight: InvestorSessionPreflightReceipt,
        *,
        observed_price: str | None,
        snapshot_at: datetime | None = None,
        price_kind: str = "VALUATION",
    ) -> dict[str, object]:
        cutoff = aware_time(snapshot_at or preflight.as_of)
        preflight_at = aware_time(preflight.as_of)
        if cutoff > preflight_at:
            raise ValueError("entry snapshot cannot use a future cutoff")
        same_observation = cutoff == preflight_at
        if same_observation and instrument_id in preflight.context.recommended_instruments:
            research_status = "RECOMMENDED"
        elif same_observation and instrument_id in preflight.context.researched_instruments:
            research_status = "RESEARCHED"
        else:
            research_status = "UNAVAILABLE"
        snapshot: dict[str, object] = {
            "first_observed_price": observed_price,
            "first_observed_price_as_of": cutoff.isoformat() if observed_price else None,
            "first_observed_price_source": price_kind,
            "market_regime": (
                preflight.regime.state.value
                if same_observation and preflight.regime.available and preflight.regime.state
                else None
            ),
            "research_status": research_status,
            "material_events": [
                event.summary
                for event in preflight.context.material_events
                if event.available_at <= cutoff and event.instrument_id in {None, instrument_id}
            ][:5],
            "note": "按可靠成交时点或首次可核实观察时点冻结；不把后来信息倒填进历史。",
        }
        return snapshot

    def _formal_research_snapshot(
        self, instrument_id: str, as_of: datetime, *, account: str, lane: str,
        start: datetime | None = None, first: bool = False, recommended_only: bool = False,
    ) -> dict[str, object]:
        """Stream eligible sealed receipts in temporal order, with explicit owner and cycle."""
        store = getattr(self.subjects, "store", None)
        if store is None:
            return {}
        canonical = normalized_instrument(instrument_id)
        key = (canonical, account, lane, as_of.isoformat(), str(start), str(first),
               str(recommended_only))
        if key in self._research_snapshot_cache:
            return deepcopy(self._research_snapshot_cache[key])
        market, _, symbol = canonical.partition(":")
        order = "ASC" if first else "DESC"
        kinds = ("'RESEARCHED'" if first else "'RECOMMENDED','MONITOR_ENROLLED'"
                 if recommended_only else "'RECOMMENDED','RESEARCHED','MONITOR_ENROLLED'")
        known = "max(julianday(e.available_at),julianday(a.created_at))"
        args = [canonical, f"{symbol}.{market}", as_of.isoformat()]
        after = ""
        if start and first:
            after = f"AND {known}>=julianday(?)"
            args.append(start.isoformat())
        sql = (
            "SELECT e.event_type,e.available_at,e.request_id,a.created_at,a.object_hash,"
            "a.artifact_id FROM research_subject_events e JOIN artifact_registry a "
            "ON a.artifact_id=e.artifact_id "
            f"WHERE e.event_type IN ({kinds}) AND e.instrument_id IN (?,?) "
            "AND a.type='RecommendationResearchReceipt' AND e.request_id IS NOT NULL "
            f"AND {known}<=julianday(?) {after} ORDER BY {known} {order},e.event_id"
        )
        result: dict[str, object] = {}
        with store.connect() as connection:
            for row in connection.execute(sql, args):
                known_at = max(aware_time(row["available_at"]), aware_time(row["created_at"]))
                if known_at > as_of or (first and start and known_at < start):
                    continue
                try:
                    compact = self._verified_research(row, canonical, account, lane, start, as_of)
                except (OSError, UnicodeError, ValueError, TypeError, StorageError, sqlite3.Error):
                    continue
                if compact:
                    result = {**compact, "knowledge_as_of": known_at.isoformat(),
                              "receipt_id": row["artifact_id"]}
                    break
        self._research_snapshot_cache[key] = result
        return deepcopy(result)

    def _verified_research(self, row, instrument, account, lane, start, as_of) -> dict[str, object]:
        store = self.subjects.store
        objects = ObjectStore(
            store.path.parent / "objects" / "sha256", state=StateStore(store.path)
        )
        raw = json.loads(objects.get_bytes(row["object_hash"]))
        contract = raw.get("request_contract") or {}
        if (
            row["artifact_id"] != raw.get("receipt_id")
            or row["request_id"] != raw.get("request_id")
            or contract.get("request_id") != row["request_id"]
            or contract.get("account_id") not in {None, account}
            or not (raw.get("publication") or {}).get("formal_recommendation_allowed")
        ):
            return {}
        personal = row["event_type"] == "RESEARCHED"
        source = raw if personal else {**raw, "holding_reviews": []}
        compact = self._compact_research_snapshot(source, instrument, as_of)
        if personal:
            if not compact.get("holding_reviewed") or (start and aware_time(raw["as_of"]) < start):
                return {}
            preflight = store.get_preflight_for_request(row["request_id"])
            if preflight is not None:
                if preflight.context.aggregate_revision != compact.get("holding_revision"):
                    return {}
                owners = {
                    (pos.account_id, pos.lane.value)
                    for side in (preflight.context.actual, preflight.context.paper)
                    for pos in side.positions
                    if normalized_instrument(pos.instrument_id) == instrument
                    and pos.quantity > 0 and contract.get("account_id") in {None, pos.account_id}
                }
                if owners != {(account, lane)}:
                    return {}
            else:
                return {}
        elif not compact.get("recommended"):
            return {}
        # Existing seal/replay owns hash, DAG, portfolio and publication invariants.
        _verified_object(store.path, row["artifact_id"], row["object_hash"])
        if personal:
            self._attach_plan(compact, instrument, store, objects, aware_time(raw["as_of"]))
        return compact

    @staticmethod
    def _attach_plan(compact, instrument, store, objects, cutoff) -> None:
        """Follow the held account's sealed review to its immutable plan, never the latest plan."""
        from astock.research.lifecycle_repository import LifecycleRepository

        with store.connect() as conn:
            row = conn.execute(
                "SELECT plan_id FROM holding_review_index WHERE object_hash=? AND position_id=?",
                (compact.get("holding_review_hash"), compact.get("position_id")),
            ).fetchone()
        if row is None:
            return
        repository = LifecycleRepository(StateStore(store.path), objects)
        plan = repository.get_plan(row["plan_id"])
        if plan is None or plan.position_id != compact.get("position_id") or not plan.as_of:
            return
        company = plan.company_id.removeprefix("company:")
        if normalized_instrument(company) not in {instrument, instrument.split(":")[-1]}:
            return
        if plan.as_of > cutoff or plan.plan_id != row["plan_id"]:
            return
        text = [str(rule["description"]) for rules in (
            plan.price_rules, plan.fundamental_rules, plan.event_rules
        ) for rule in rules if rule.get("description")]
        text.extend(plan.add_conditions + plan.trim_conditions + plan.exit_conditions)
        text.extend(plan.invalidation_conditions)
        if text:
            compact["triggers"] = "；".join(
                dict.fromkeys(short(condition, 160) for condition in text)
            )[:960]
            compact["monitoring_plan_id"] = plan.plan_id

    @staticmethod
    def _compact_research_snapshot(
        payload: object,
        instrument_id: str,
        cutoff: datetime,
    ) -> dict[str, object]:
        """Read compact public-safe facts from one already-sealed recommendation receipt."""

        if not isinstance(payload, dict):
            return {}
        receipt_as_of = payload.get("as_of")
        if not isinstance(receipt_as_of, str):
            return {}
        try:
            at = datetime.fromisoformat(receipt_as_of)
            target = normalized_instrument(instrument_id)
        except ValueError:
            return {}
        if at.tzinfo is None or at.utcoffset() is None or at > cutoff:
            return {}

        # Bare company IDs are usable only when this sealed receipt binds the identity.
        identities: dict[str, set[str]] = {}
        for row in [
            *payload.get("holding_reviews", []),
            *(payload.get("portfolio") or {}).get("positions", []),
        ]:
            code = row.get("instrument_id")
            bound = row.get("account_instrument_id") or (
                row.get("declaration_rule") or {}
            ).get("instrument_id")
            if isinstance(code, str) and isinstance(bound, str):
                identities.setdefault(code, set()).add(normalized_instrument(bound))

        def matching(items: object, *, id_key: str = "instrument_id") -> dict[str, Any] | None:
            if not isinstance(items, list):
                return None
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get(id_key), str):
                    continue
                try:
                    identity = str(item[id_key])
                    if (
                        normalized_instrument(identity) == target
                        or identities.get(identity) == {target}
                    ):
                        return item
                except ValueError:
                    continue
            return None

        narrative = matching(payload.get("candidate_narratives"))
        fundamental = matching(payload.get("fundamentals"))
        financial = matching(payload.get("financial_quality"))
        governance = matching(payload.get("governance"))
        valuation = matching(payload.get("valuations"))
        ranking = matching(payload.get("candidate_rankings"))
        review = matching(payload.get("holding_reviews"))
        if not any((narrative, fundamental, financial, governance, valuation, ranking, review)):
            return {}

        result: dict[str, object] = {"as_of": receipt_as_of}
        result.update(research_controls(payload, matching, review, narrative))
        if narrative is not None:
            thesis = narrative.get("investment_thesis")
            why_now = narrative.get("why_now")
            if isinstance(thesis, str) and thesis.strip():
                result["investment_thesis"] = thesis.strip()
            if isinstance(why_now, str) and why_now.strip():
                result["why_now"] = why_now.strip()
        if fundamental is not None:
            years = fundamental.get("analyzed_complete_years")
            quarters = fundamental.get("analyzed_quarters")
            ttm = fundamental.get("ttm_reconstructed")
            if isinstance(years, int) and isinstance(quarters, int) and isinstance(ttm, bool):
                result["fundamental"] = f"已复核{years}个完整年度和{quarters}个季度" + (
                    "，并重构最近十二个月数据" if ttm else ""
                )
        industry_id = ranking.get("industry_id") if ranking else None
        industries = payload.get("industries")
        if isinstance(industry_id, str) and isinstance(industries, list):
            for industry in industries:
                if not isinstance(industry, dict) or industry.get("industry_id") != industry_id:
                    continue
                phase = industry.get("cycle_phase")
                competition = industry.get("competitive_intensity")
                parts = [industry_id]
                if isinstance(phase, str) and phase:
                    parts.append(f"周期位置：{phase}")
                if isinstance(competition, str) and competition:
                    parts.append(f"竞争强度：{competition}")
                risks = industry.get("industry_risks")
                if isinstance(risks, list) and risks and isinstance(risks[0], str):
                    parts.append(f"主要行业风险：{risks[0]}")
                dimensions = industry.get("dimensions") or {}
                for field in ("demand", "pricing", "value_chain_bargaining_power"):
                    if value := dimensions.get(field):
                        parts.append(short(value, 100))
                result["industry"] = "；".join(parts)
                result["competitors"] = dimensions.get("competition") or competition or ""
                break
        macro = payload.get("macro")
        if isinstance(macro, dict):
            labels = (
                ("macro_regime", "宏观"),
                ("liquidity_regime", "流动性"),
                ("risk_appetite", "风险偏好"),
                ("policy_bias", "政策取向"),
            )
            parts = [
                f"{label}：{macro[key]}"
                for key, label in labels
                if isinstance(macro.get(key), str) and macro[key]
            ]
            if parts:
                result["macro"] = "；".join(parts)
        if financial is not None:
            parts = []
            score = financial.get("accounting_quality_score")
            opinion = financial.get("audit_opinion")
            if score is not None:
                parts.append(f"会计质量评分{score}/100")
            if isinstance(opinion, str) and opinion:
                labels = {"STANDARD_UNQUALIFIED": "标准无保留意见", "QUALIFIED": "保留意见",
                          "ADVERSE": "否定意见", "DISCLAIMER": "无法表示意见"}
                if label := labels.get(opinion, None if opinion.isupper() else opinion):
                    parts.append(f"审计意见：{label}")
            veto = financial.get("critical_veto")
            if veto is True:
                reasons = financial.get("critical_veto_reasons")
                if isinstance(reasons, list) and reasons and isinstance(reasons[0], str):
                    reason = reasons[0] if not reasons[0].isupper() else "财务风险审查未通过"
                    parts.append(f"存在重大否决项：{reason}")
            else:
                flags = financial.get("red_flags")
                if isinstance(flags, list) and flags and isinstance(flags[0], str):
                    flag = flags[0] if not flags[0].isupper() else "财务异常待复核"
                    parts.append(f"主要关注：{flag}")
            if parts:
                result["financial_audit"] = "；".join(parts)
        result.update(governance_and_valuation(governance, valuation))
        return result

    @staticmethod
    def _load(path: Path) -> dict[str, Any]:
        if not path.exists():
            if any(path.parent.glob("*.md")):
                raise ValueError("missing projection cache; existing documents retained")
            return {}
        if path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError("projection cache exceeds bounded document size")
        value = json.loads(path.read_text(encoding="utf-8"))
        return PositionDocumentProjector._validate_state(value)

    @staticmethod
    def _validate_state(value: object, *, ready_to_publish: bool = False) -> dict[str, Any]:
        """Validate only consumed fields; retain unknown additive fields and legacy caches."""
        if not isinstance(value, dict):
            raise ValueError("projection cache must contain an object")
        for key in ("active", "closed"):
            if not isinstance(value.get(key), dict) or any(
                not isinstance(item, dict) for item in value[key].values()
            ):
                raise ValueError("invalid projection cache; existing documents retained")
        as_of = value.get("as_of")
        if as_of is not None:
            if not isinstance(as_of, str):
                raise ValueError("invalid projection timestamp")
            moment = datetime.fromisoformat(as_of)
            if moment.tzinfo is None or moment.utcoffset() is None:
                raise ValueError("projection timestamp must be timezone-aware")
        if ready_to_publish and (as_of is None or not isinstance(value.get("monitor_plan"), str)):
            raise ValueError("document generation is incomplete")
        watch = value.get("watch")
        if not isinstance(watch, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("instrument_id"), str)
            or (item.get("reason") is not None and not isinstance(item["reason"], str))
            for item in watch
        ):
            raise ValueError("invalid watch projection")
        for item in value["active"].values():
            if any(
                not isinstance(item.get(key), str)
                for key in ("lane", "account_id", "instrument_id", "quantity", "first_seen_at")
            ):
                raise ValueError("invalid active projection identity")
            if "average_cost" not in item:
                raise ValueError("active projection omitted its cost availability")
            snapshot = item.get("entry_snapshot")
            if not isinstance(snapshot, dict):
                raise ValueError("invalid entry snapshot")
            status = snapshot.get("research_status")
            if status is not None and not isinstance(status, str):
                raise ValueError("invalid research status")
            observed_price = snapshot.get("first_observed_price")
            if observed_price is not None and not isinstance(observed_price, str):
                raise ValueError("invalid first observed price")
            observed_source = snapshot.get("first_observed_price_source")
            if observed_source is not None and observed_source not in {
                "VALUATION",
                "TRADE",
                "TRANSFER",
            }:
                raise ValueError("invalid first observed price source")
            observed_at = snapshot.get("first_observed_price_as_of")
            if observed_at is not None:
                if not isinstance(observed_at, str):
                    raise ValueError("invalid first observed price timestamp")
                observed_moment = datetime.fromisoformat(observed_at)
                if observed_moment.tzinfo is None or observed_moment.utcoffset() is None:
                    raise ValueError("first observed price timestamp must be timezone-aware")
            formal = snapshot.get("formal_research")
            if formal is not None:
                if not isinstance(formal, dict):
                    raise ValueError("invalid formal research snapshot")
                research_at = formal.get("as_of")
                if not isinstance(research_at, str):
                    raise ValueError("formal research snapshot omitted its timestamp")
                research_moment = datetime.fromisoformat(research_at)
                if research_moment.tzinfo is None or research_moment.utcoffset() is None:
                    raise ValueError("formal research timestamp must be timezone-aware")
                for field in (
                    "investment_thesis",
                    "why_now",
                    "fundamental",
                    "industry",
                    "macro",
                    "financial_audit",
                    "governance",
                    "research_price",
                ):
                    if formal.get(field) is not None and not isinstance(formal[field], str):
                        raise ValueError("formal research snapshot contains an invalid field")
            events = snapshot.get("material_events", [])
            if not isinstance(events, list) or any(not isinstance(event, str) for event in events):
                raise ValueError("invalid entry event summaries")
            current = item.get("current_events", {})
            if not isinstance(current, dict):
                raise ValueError("invalid current event summaries")
            for event in current.values():
                if (
                    not isinstance(event, dict)
                    or not isinstance(event.get("summary"), str)
                    or not isinstance(event.get("available_at"), str)
                ):
                    raise ValueError("invalid current event summary")
                available = datetime.fromisoformat(event["available_at"])
                if available.tzinfo is None or available.utcoffset() is None:
                    raise ValueError("event availability must be timezone-aware")
            if item.get("market_value") is not None and "price_from_valuation" not in item:
                raise ValueError("valuation projection is incomplete")
        return value

    def _commit(self, state: dict[str, Any]) -> None:
        # Commit intent first, publish all readable views, then move the pointer.
        # The same state can be replayed after interruption at every write boundary.
        pending = self.root / ".projection.pending.json"
        self._write(
            pending,
            json.dumps(
                {"state": state, "hash": content_hash(state)}, ensure_ascii=False, sort_keys=True
            ),
        )
        self._publish(state)
        self._write(
            self.root / ".projection.json",
            json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
        )
        pending.unlink(missing_ok=True)

    def _recover_pending(self) -> None:
        pending = self.root / ".projection.pending.json"
        if not pending.exists():
            return
        if pending.stat().st_size > 16 * 1024 * 1024:
            raise ValueError("pending document generation is too large")
        envelope = json.loads(pending.read_text(encoding="utf-8"))
        state = envelope.get("state") if isinstance(envelope, dict) else None
        if not isinstance(state, dict) or envelope.get("hash") != content_hash(state):
            raise ValueError("pending document generation failed integrity check")
        self._publish(state)
        self._write(
            self.root / ".projection.json",
            json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
        )
        pending.unlink(missing_ok=True)

    def _publish(self, state: dict[str, Any]) -> None:
        self._validate_state(state, ready_to_publish=True)
        documents = {
            "当前持仓.md": render_active(state, state["as_of"]),
            "已结束交易.md": self._render_closed(state["closed"]),
            "主动跟踪计划.md": state["monitor_plan"],
        }
        for name, text in documents.items():
            self._write(self.root / name, text)

    @staticmethod
    def _write(path: Path, text: str) -> None:
        content = text.rstrip() + "\n"
        if path.exists() and path.read_text(encoding="utf-8") == content:
            return
        try:
            atomic_write_text(path, content)
        except StorageError as exc:
            # Preflight's existing optional-document fallback accepts OSError.
            raise OSError("optional position document write failed") from exc

    @staticmethod
    def _render_closed(closed: dict[str, Any]) -> str:
        lines = ["# 已结束交易", ""]
        for item in closed.values():
            lines += [
                f"## {item.get('instrument_id', '未知标的')}",
                f"首次记录：{item.get('first_seen_at', '未知')}；"
                f"确认已无持仓的核对时间：{item.get('closed_at', '未知')}。",
                f"实际进入记录时间：{item.get('entry_trade_time', '尚缺可核实的成交记录')}。",
                f"实际退出记录时间：{item.get('exit_trade_time', '尚缺可核实的成交记录')}。",
                "首次记录与核对时间只用于跟踪；没有成交凭证时，不把它们冒充实际买卖时间。",
                f"收益：{item.get('realized_return', '尚未核实')}。",
                "",
            ]
        if len(lines) == 2:
            lines.append("暂无已结束交易。")
        return "\n".join(lines)
