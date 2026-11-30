---
name: macro-policy-regime
description: Build point-in-time macro and policy regime profiles and trace their transmission into an A-share industry or company. Use for Research Team MACRO/POLICY tasks, cycle positioning, liquidity conditions, or policy-dependent theses.
---

# 宏观与政策传导

## Inputs and authority

Use the [shared team execution contract](../../../docs/architecture/research-specialist-skills-crosswalk.md#shared-execution-contract) for task dispatch, registration and recovery. Load this role's method only; reuse the coordinator's ready-task snapshot.

- Consume only a ready `macro-regime` or `policy-regime` task from the existing `ResearchTeamPlan`; do not create a parallel plan, router, state store, or evidence model.
- Preserve the plan's company/full-market scope, `as_of`, acquisition report, upstream task lineage, and point-in-time availability boundary.
- Primary authority is official first: PBOC, NBS, MOF, NDRC, State Council, CSRC, official ministries/regulators and exchanges. Secondary research may explain mechanisms but cannot replace a material official policy or statistic.

## Procedure

1. Freeze every release vintage and distinguish announcement date, effective date, observation period, revision vintage and availability time. Historical/prospective work rejects releases unavailable at `as_of`.
2. Build an explicit transmission chain: policy or macro shock → rates/credit/liquidity/demand/input cost/FX/regulation → industry economics → company driver. Mark every link as observed, supported inference, or unresolved.
3. Produce a base regime plus upside/downside alternatives, leading indicators, lag assumptions, invalidation conditions and the next authoritative release that can change the state.
4. Reconcile material conflicts with another authoritative series or document. Do not jump from a headline to a stock direction.

When an API/SDK fails or leaves a material public fact unresolved, reuse bound originals first.
Record the concrete fact in `PolicyRegimeProfile.missing_public_facts`. A role submission with
these gaps returns `PUBLIC_FACT_MISSING` and actionable `web_requests`. Execute the returned
`web-tool-run` operations using this invocation's observed capabilities, complete the host
handoff, open the issuing authority's original, and register dated Evidence through the existing
source workflow. Use that Evidence in the repaired role submission. Keep independent tasks moving.
Search snippets and empty API responses do not establish execution. When a local official GET
also fails, execute the returned host FETCH request. Reuse a bound Web result's page `content`
(including the existing search-content cache); never substitute its `snippet`. Macro capture
preserves this as derived text, its original observation time and Web lineage. Directly checkable
clauses, actors, dates and amounts can close their public-fact gaps; absence of raw HTML bytes
does not force an UNKNOWN. Such a page is not a PDF original or exhaustive feed/absence proof.
Reserve uncertain outcome language for genuinely unobserved future effects, such as conditional
demand or future receipts.

For the money and authority analysis, populate only material `responsibilities`. Identify the
jurisdiction, actor, function and specific remit at that time. If the displayed name is translated
or normalized, set `source_name` to the authority's name as printed in the bound original.
An agency can fund, execute and oversee different measures. Separate an appropriation, allocation,
procurement award, payment, and the issuer's verified receipt. For tariff measures, trace the price
rule to project economics without inventing a fiscal transfer. A meeting date alone cannot establish
private intent. Use the spelling, legal remit and dates found in the original for each jurisdiction.

For material policy measures populate `PolicyRegimeProfile.measures`. Separate instruments in
mixed policies. Cite the exact Evidence excerpt for each proposed, signed, published, effective
or observed action. Record executor, affected business, funding source when known, stage and
falsifier. For a cash receipt, bind the existing validated FACT claim `policy.cash_received`
for the same issuer, measure and receipt date to its reviewed supporting Evidence. A grant
announcement, approval or forecast supports its own stage. Leave unknown dates empty. Non-fiscal regulation need not pass through disbursement or cash receipt.

Trace the material channels through the existing `IndustryResearchOutcome.transmission`:
- Operating effects: demand, orders, capacity, prices, costs, inventory and cash conversion; inspect supplier/channel/approval bottlenecks with `OperatingDependency`.
- Asset pricing: financing cost, discount rates/risk premia and FX. Opposite signs across these channels may coexist. Unknown lags remain unknown; do not assign a fixed delay.
- Convert supported hypotheses into `DriverInputValue.verification` bounds, falsifiers and the next review event, preserving Claim/Evidence lineage. State who can execute, who qualifies and which funding conditions apply; document publication, legal effect and observed execution separately.
- FCFF excludes financing interest; do not deduct the same interest shock in FCFF and again in WACC. For normalized multiples declare matching `normalized_metric_basis` and `valuation_multiple_basis`: parent net income × PE is PARENT_EQUITY; EBITDA × EV/EBITDA is ENTERPRISE and uses the existing equity bridge. Metric semantics stay in the supported assumption note.

Select only relevant audited Skills; expand their linked ArgumentUnits only when the source is needed. Do not add a knowledge or token-telemetry prerequisite to ordinary macro research.

## Required output contract

- Produce `MacroResearchOutcome` for `macro-regime` and `PolicyRegimeProfile` for `policy-regime`; preserve the admitted task's scope and point-in-time evidence.
- Return exactly the readiness keys owned by the frozen task; a market policy task can own no keys. Typed, evidence-bound policy work with explicitly unknown effects is still valid. Set an owned check true only when its corresponding facts, transmission and limits are supported; keep partial company work false and repair the affected branch.

## Output

Return the registered typed regime artifact IDs, the frozen current/base/upside/downside state, only the transmission links that matter, next release checkpoints, unresolved conflicts and falsifiers. Keep broad commentary out unless it changes the named industry/company decision.

## Gates and abstention

First recover material public gaps through the shared contract while independent work continues. Abstain from the affected formal conclusion and leave its check false when release vintage is unclear, policy text is unavailable, material data conflict is unresolved, the transmission path is only narrative, or the requested horizon lies outside the evidence. An unresolved public-source gap returns to the continuation/evidence workflow; it is not an investor conclusion.

## Verification

- Verify no later vintage entered a historical decision and no macro/policy fact was inferred from search snippets.
- This Skill produces macro/policy research and does not write the paper ledger.

## Workflows

- [`docs/workflows/workflow-current-company-research.md`](../../../docs/workflows/workflow-current-company-research.md)
- [`docs/workflows/workflow-full-market-research-team.md`](../../../docs/workflows/workflow-full-market-research-team.md)

## Prohibitions

- Do not use future releases, revised vintages unavailable at `as_of`, or later policy outcomes in historical work.
- Do not let community commentary satisfy `MACRO_REGIME` or `POLICY_REGIME`.
- Do not infer a company BUY/SELL result directly from macro direction.
- Do not create a real order or change portfolio weights.

