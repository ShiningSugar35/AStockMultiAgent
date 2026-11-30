# Workflow — Financial Integrity

## When to use

Use for questions about reported financial credibility, cash-flow quality, accounting consistency, audit issues, abnormal ratios, or when formal company research requires certified financial inputs.

Primary skill: `$financial-integrity-audit` with `$evidence-investigation` for unresolved official facts.

## Flow

1. **Bind the company identity and period**
   - Use one explicit A-share identity and requested reporting period.
   - For current research, reuse the exact current instrument identity if available; historical audits require period-appropriate source availability.

2. **Acquire structured financial hints**
   - Run the current/recorded financial source path as appropriate.
   - EastMoney/Sina are `SECONDARY_STRUCTURED`: useful for locating/cross-checking values, never sufficient by themselves for statutory certification.
   - A primary-provider failure should trigger capability-routed backup-provider fallback when the requested period/table can still be located safely; provider names must not be a deep-research admission condition.
   - Resolve API/layout gaps through backup providers, authoritative Web and original statements before deciding that data is unavailable. Keep the native `FinancialIntegrityEvidencePack` status unchanged. A verified PARTIAL pack may support completed bounded qualitative research through the same DAG when `reviewed_financial_member` accepts its company-matched `FinancialQualityAssessment`, reviewed native gaps and official evidence. Research completion does not claim complete numerical coverage; precise valuation still requires its own complete measurement inputs.
   - Never fabricate missing statement scope, currency, unit or period semantics to make a provider parse succeed.

3. **Return to official evidence**
   - Locate the exact annual/quarterly/semiannual report from CNINFO, exchange, issuer IR or another registered official publisher. When CNINFO is used for exact report recovery, enumerate all pages and fail closed on duplicate/truncated/ambiguous/terminal pagination; a first-page miss is not negative proof. After a CNINFO `ProviderError`, record that failure once and continue through an approved official exact-item path rather than repeatedly striking the same failed capability.
   - Freeze the official PDF/source snapshot before certifying values. The financial release must persist typed `official_lineage_kind`, all `official_lineage_snapshot_ids`, and `official_exhaustive_proof_allowed`; every referenced snapshot/object must verify.
   - `CNINFO_EXHAUSTIVE_ENUMERATION` may support full-page proof. `OFFICIAL_WEB_EXACT_ITEM_ADMISSION` proves only the known admitted report and must keep exhaustive proof false.
   - The evidence must prove table, consolidated/parent scope, period column, subject, value and unit.

4. **Normalize only proven units and semantics**
   - Convert units deterministically only when the provider/report explicitly states them.
   - Keep quarterly duration semantics explicit; do not silently turn YTD into single-quarter or TTM numbers.
   - Conflicting official values remain conflicts until resolved.

5. **Run the audit**
   - Use `financial-audit` / `financial-audit-status` and existing FinancialIntegrity services.
   - Recalculate balance/cash identities and approved ratios from frozen evidence.
   - Apply industry-conditioned rules only when the company profile supports them.

6. **Classify gaps by actual accounting obligation and report period**
   - Missing an official report, invalid issuer/period/statement unit, unusable source lineage, a required core identity input, or a disputed official value remains `NEEDS_INFO`; it is never zero or a presumed PASS. A report's blank optional line is not a reported zero; a separately calculated identity residual must retain its formula and input lineage.
   - The active versioned `configs/financial_rules.yaml` owns each rule's applicability. `conditional_missing_periods` plus optional `conditional_missing_fields` specify report-period-specific *nonblocking absences*, not which facts an LLM may fabricate. When a conditional field is not verified, emit `NOT_EVALUATED` with `not_evaluated_fields` and an explicit reason; this does **not** assert that the issuer omitted the disclosure, and is not a successful check. Verified inputs always run the original formula, including high-severity accounting discrepancies. An explicitly requested rule always requires its own inputs.
   - Balance-sheet and cash-flow identities retain strict numerical reconciliation when all required verified inputs are available; missing a core field is not silently replaced by zero or waived. Descriptive ratios (e.g. receivables, inventory, prepayments) may remain unevaluated when they lack an optional input; this cannot suppress other factual gaps.
   - Critical identities are derived from versioned rule metadata (`default_enabled` + `IDENTITY` + `HIGH`), not security-specific names. All currently registered industries, including `RESOURCE_MINING`, must retain these equations; a profile exclusion or conditional-missing switch cannot turn a high-severity identity into `NOT_APPLICABLE`/`NOT_EVALUATED`. This cross-rule schema check concerns only the indispensable accounting equations; report-period-specific supplementary checks and nonbinding descriptors remain adaptive. The v3 rule-registry identity causes recomputation instead of silently reusing an older decision under changed applicability.
   - Provider schema drift or a changed PDF layout is a provider/normalization diagnostic, not automatically company misconduct. Use `configs/financial_field_mappings.yaml` with explicit **reviewed exact official-label aliases**, including their original value/period/unit evidence, rather than writing an ever-looser regex. Aliases are distinct from fuzzy search: conflicting label matches, duplicate equivalent rows, wrong currency or scope remain unadmitted. The dividend cash-paid field cannot accept generic dividend-plus-interest aliases.
   - An open genuine official conflict remains unresolved; do not choose the convenient value. A secondary-vendor-to-official disagreement remains a source quality review signal even when the official number is certified and used for deterministic equations.
   - When the official source is certified **or its PDF has passed formal official-web source admission but a changed layout prevents financial certification**, ask the active host LLM to inspect bounded source pages via `financial-presentation-context` (use `--market XSHE --allow-capture` explicitly for a pre-certification source), produce the typed `FinancialPresentationProposal`, and run `financial-presentation-review`/`financial-presentation-rule-preview`. This is evidence-bound **SHADOW only**: exact text/row/number validation uses the current FinancialPdfCertifier, while an issuer's purported adoption still requires an independent accounting interpretation. Missing contextual model output cannot invalidate already certified accounting numbers; the preview never changes active rule mappings. See [financial presentation semantics](../architecture/financial-presentation-semantics-v1.md).

   - **User-authorized, production eligible (versioned CAS30 only):** Unlike the LLM's shadow preview, `configs/financial_presentation_standards.yaml` now allows per-issuer evidence-gated standard *selection*. Require an already `CERTIFIED` exact official financial release, the issuer's expressly cited actual adoption date and standard, correct consolidated scope/CNY and separately reviewed accounting semantics; use `financial-presentation-admit <proposal.json> --reviewed-by ... --review-note ... --approve` to register the immutable `FinancialStandardAdmission`. Then `financial-presentation-production-audit <admission-id>` revalidates the original frozen proposal, independent review and release against PIT/industry/version and runs existing FinancialIntegrityService calculations. No admission ID = legacy behavior; IFRS18 is not yet eligible for A-share official certified numeric use, and new CAS30 statement subtotals not covered by current field mapping are not claimed certified. Missing adoption evidence or only an admitted but **uncertified** PDF remains research-only. Deactivation is `production_enabled: false` or omit the admission ID. This does not change publication/trading authority; see [current contract](../architecture/financial-presentation-semantics-v1.md).

7. **Feed formal research**
   - Reuse `ResearchTeamService.reviewed_financial_member` for the shared financial boundary. Native COMPLETE packs plus formal accounting-quality evidence retain their quantitative eligibility. A safe PARTIAL pack additionally needs explicit `reviewed_gap_ids`, a sourced `QualitativeResearchBasis`, authentic same-company official originals, and no conflict, blocking accounting gap or CriticalVeto. Such a case may complete formal qualitative company/Committee/Portfolio research, while unavailable ratios and precise valuations remain unclaimed. Optional measurements do not become global company vetoes.
   - An LLM may identify missing sources, propose a new field synonym or choose an industry-specific research method, but may not declare a source verified, change the financial period, override a real accounting discrepancy, or publish a recommendation without the existing independent research/Committee/Portfolio publication conditions.
   - Secondary hints may still support provisional investor explanation when clearly labelled and independently corroborated, but cannot masquerade as certified FinancialIntegrity.

## Output

Explain in investor language: which statements reconcile, cash-flow/earnings quality, material anomalies, whether evidence is official and complete, and what remains uncertain. Do not accuse fraud from a model anomaly alone.

## Stop conditions

- Community content cannot be the source of a reported financial fact.
- Unsupported ratios/peer percentiles/anomaly scores stay unavailable rather than estimated.
- No financial audit can authorize a trade or bypass Committee/portfolio risk controls.
