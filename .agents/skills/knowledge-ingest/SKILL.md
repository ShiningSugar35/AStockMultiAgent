---
name: knowledge-ingest
description: Ingest approved local Markdown/PDF/DOCX documents and process preserved knowledge evidence for audited methods. Use for local investment books, user-approved files or existing immutable snapshots. Online community author collection is retired.
---

# 本地知识摄取

1. Confirm an approved local file or existing immutable snapshot and its configured source identity. Missing local material is not permission to restart online author collection.
2. Use existing commands: `uv run astock private-pdf-ingest --help` or `uv run astock private-docx-ingest --help`, then supply the approved file, source identity and immutable version. Freeze bytes before parsing and preserve source/hash lineage; partial parsing must not claim complete coverage.
3. Reuse `knowledge-local-coverage` / `knowledge-coverage-audit` for preserved material when needed. Report known local coverage and unresolved gaps; historical author metadata is compatibility evidence, not a mandate to enumerate or refresh online histories.
4. Retain SourceItem → ParagraphUnit → ArgumentUnit lineage. Freeze image bytes and their location before OCR; keep OCR separate and preserve adjacent context. An image between a claim and conclusion uses `MERGE_WITH_BOTH`; unknown/low-confidence/incomplete context remains `NEEDS_REVIEW`. Do not distill an isolated paragraph.
5. Review candidate methods with premises, falsifiers, applicability and exact source references. Before activation use the existing Knowledge Skill Audit: immutable input/hash, independent authoritative support and one `KEEP / KEEP_SCOPED / REVISE / RETIRE` decision. `REVISE` creates a new object. Source review alone does not grant production authority.
6. Publish only the audited active registry through existing commands. Keep market calls, named-company forecasts and unverifiable actor intent as historical cases; popularity does not admit a method. `formal_committee_weight_allowed=false` remains binding; alpha-like rules require their own prospective qualification.
7. Let existing lifecycle/knowledge GC handle unreferenced retired material after dependency and retention checks. Protect active evidence and minimum referenced parents; do not create backup directories or preserve every historical payload indefinitely.

## 本地 Markdown 导出

从 `configs/knowledge_local_exports.yaml` 取获准的来源与项目内路径。配置可在用户授权后更新；实际可用性取决于原件。用原始字节的 SHA-256 建立项目内 JSON 清单，包含 `source_id`、`expected_sha256`、`items`。逐项阅读，填写稳定 `content_id`、`content_type`（`answers`、`articles`、`thoughts`）、从 1 开始的闭区间 `start_line`/`end_line`。各项按原序排列，跨度互不重叠。填写 `format`（`markdown` 或从原行解码 title/body 的 `json_item`），只在已核实完整正文时标 `completeness=COMPLETE`，材料残缺标 `NEEDS_REVIEW`。缺少论证必需的外部原件时填 `required_external_material=true`。普通文献引用可保留；缺失图像依据的条目留待复核。

运行 `uv run astock knowledge-import-local-markdown <导出.md> --manifest-path <清单.json>`。原件若带有来源、条目身份或内容类型，清单须与原件一致。程序按配置限制物理行数与整批派生段落数，将原件按字节冻结，派生段落保存来源哈希与原始行号。显式加 `--build-arguments` 会在本次有完整条目时，仅为本次清单中已核实的完整正文版本构建现役语义单元；继续候选审计时使用返回的 `run_id`。回报实得条数、待复核数和重复数。只取得历史审计表时记录实际导入 0。

## Workflows

- [Local knowledge and preserved evidence](../../../docs/workflows/workflow-knowledge-ingest.md)

## Output

Return the local ingestion manifest, snapshot/hash references, actual parse/coverage state, unresolved review items and audited registry identity/count when relevant. Do not require an `AuthorCollectionCoverageReport` for every online author/content type or claim a full online history from a local file. Keep private paths/text out of logs and ordinary user output.

## Prohibitions

- Do not use logged-in browsers, MCP, HTTP recovery, pagination or capture schedulers to collect community author histories; that online lane is retired.
- Do not treat empty/failed parsing as proof of absent content, incomplete coverage as complete, or an audited source as an active method without admission.
- Do not overwrite original evidence, export private text without authorization, or admit a social opinion/backtest directly into weights or the ledger.
