---
name: financial-integrity-audit
description: Audit financial consistency, recalculated metrics, document conflicts, and industry-conditioned red flags for an A-share company. Use for financial-statement checks, suspicious accounting signals, cash-flow quality, audit opinions, governance concerns, or requests to verify whether reported figures reconcile.
---

# 财务可信度审计

1. For normal research, start from the current acquisition/FinancialIntegrity lineage and run `uv run astock context-plan`; use `uv run astock probe` only for explicit capability diagnostics. Confirm source versions, units, periods, and point-in-time availability.
2. Run deterministic statement identities and metric recalculation before anomaly models.
3. Select the correct industry profile; never apply industrial-company thresholds mechanically to banks or insurers.
4. Bind every finding to evidence or label it as a data gap. Read `DSO_TTM_DAYS` with CFO, seasonality, acquisitions, bills, contract assets and scope changes. For dividend sustainability use `DIVIDEND_CASH_COVERAGE`, actual ordinary-shareholder payouts, capex, debt service, one-offs and index constituent changes. Missing data leaves the relevant claim unknown. Neither measure authorizes a veto.
5. Escalate document conflicts; do not label a company fraudulent.
6. For verified official releases **or offline admitted official-Web PDFs still awaiting financial certification** with unresolved **semantic** presentation issues (actual CAS/IFRS adoption, year-to-date versus standalone, industry, units, restatement, consolidated versus parent or field labels), let the active LLM call `uv run astock financial-presentation-context <company_id> --period-end YYYY-MM-DD --period-type QUARTERLY`, fill `FinancialPresentationProposal` with exact source page offsets/quotes, then call `financial-presentation-review <proposal.json> --persist` and `financial-presentation-rule-preview <proposal.json>`. These are **shadow evidence only**, not alternate financial certifications, active parser changes or authoritative industry profile selections. Do not infer a standard merely from a date. Only an issuer-bound official CERTIFIED financial release with cited *actual adoption* reviewed by a separate accounting reviewer can use `financial-presentation-admit <proposal.json> --reviewed-by ... --review-note ... --approve` and then `financial-presentation-production-audit <admission-id>`; this is current CAS30 version-routing, NOT universal new-subtotal certification or trade/publication authority. If the document is captured but not officially numerically certified, or if no independent review is available, stay in shadow/needs-info. Omitting an admission ID restores legacy audit; `production_enabled: false` disables the route.

## Workflows

- [`docs/workflows/workflow-financial-integrity.md`](../../../docs/workflows/workflow-financial-integrity.md)

## Output

Validate a `FinancialAuditRequest` and run `uv run astock financial-audit <request.json>`. Produce `FinancialIntegrityEvidencePack`; missing, future, conflicting, weakly sourced, or insufficient model inputs must produce `status=NEEDS_INFO`, explicit evidence gaps, and manual tasks rather than fabricated numbers.

M3.1 statement reconciliation, M3.2 cross-period/peer/score calculations, and M3.3 robust Z-score, Isolation Forest, and PyOD ECOD are implemented. Describe an anomaly model as executed only when the evidence pack contains its frozen dataset and versioned model artifact; otherwise report `AVAILABLE_M3_3_NOT_REQUESTED` or the explicit data gap.

## Prohibitions

- Do not infer fraud from an anomaly score.
- Do not use a later enforcement action as an earlier historical input.
- Do not change the ledger or a risk hard block.
