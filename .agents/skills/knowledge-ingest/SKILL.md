---
name: knowledge-ingest
description: Ingest approved local Markdown/PDF/DOCX documents and process preserved knowledge evidence for audited methods. Use for local investment books, user-approved files or existing immutable snapshots. Online community author collection is retired.
---

# 本地知识摄取

1. Resolve the user-approved local file or existing snapshot and source identity; avoid duplicate ingestion by hash. Online author-history collection remains retired. Read links and media supplied with the approved material through existing public retrieval tools.
2. Use `private-pdf-ingest` or `private-docx-ingest` for approved files. Freeze bytes, preserve page and paragraph context, and report local coverage. Check missing public material within scope and distinguish full media or text from covers, excerpts and navigation.
3. Read the complete argument and absorb its useful reasoning into a self-contained method: decision question, premises, application steps, limits, falsifiers and minimal source locators. Unless an authoritative source establishes a factual error or there is an obvious logical error, mark a substantive ArgumentUnit READY. No extra positive-corroboration count or permanent NEEDS_REVIEW gate. Titles, greetings and text without a proposition may be recorded as NO_PROPOSITION.
4. Correct a specific mistaken premise or inference while retaining valid reasoning. Preserve time-specific observations as examples with their dates. Admission as a method does not turn historical predictions or actor-intent hypotheses into verified current facts.
5. Publish the completed review with `knowledge-methods-absorb <review.json>` into the existing audited registry. Inherit existing methods, deduplicate semantic content and read back through `KnowledgeSkillProvider`. ACTIVE methods must be available to research reasoning, policy/industry analysis, forecast assumptions and falsification. `formal_committee_weight_allowed=false` means no invented numerical voting weight or proven alpha; it does not suspend method use.
6. Let the LLM resolve applicability and changing institutions from current evidence. Follow authority, funding, implementation and business cash flow without an agency-name whitelist. Python checks financial identities and calculations; credible quantitative work takes priority, otherwise use explicitly bounded qualitative reasoning with unknown numbers left empty.
7. After absorption, run `knowledge-sources-retire` to inspect exact raw-row and object disposal, then `--confirm` when already authorized. Existing reference/FK checks protect active research and ledger dependencies. The service removes obsolete inputs through the existing lifecycle GC, creates no cold copy, and can resume object disposal using its receipt. Remove task packets and redundant intermediate files after use; retain only self-contained methods, necessary locators and minimal disposal evidence.

## 本地 Markdown 导出

从 `configs/knowledge_local_exports.yaml` 取获准的来源与项目内路径。配置可在用户授权后更新；实际可用性取决于原件。用原始字节的 SHA-256 建立项目内 JSON 清单，包含 `source_id`、`expected_sha256`、`items`。逐项阅读，填写稳定 `content_id`、`content_type`（`answers`、`articles`、`thoughts`）、从 1 开始的闭区间 `start_line`/`end_line`。各项按原序排列，跨度互不重叠。填写 `format`（`markdown` 或从原行解码 title/body 的 `json_item`），只在已核实完整正文时标 `completeness=COMPLETE`，材料残缺标 `NEEDS_REVIEW`。缺少论证必需的外部原件时填 `required_external_material=true`。普通文献引用可保留。关键图表、视频缩略图和承担论据的外部材料尚未取得时保持待复核。人工逐图确认独行 Markdown 图片只作示意、完整文字论证可独立成立时，在 `illustrative_media_lines` 填写解码后正文从 1 开始的图片行号。程序保留原件和定位并从文字派生物中剔除这些图片，不把图注或 OCR 自动当作论据；未注明的媒体仍待复核。单独核定条目的语义构建可复用同一来源和原始哈希，以仅含已选条目的清单加 `--build-arguments`。

运行 `uv run astock knowledge-import-local-markdown <导出.md> --manifest-path <清单.json>`。原件若带有来源、条目身份或内容类型，清单须与原件一致。程序按配置限制物理行数与整批派生段落数，将原件按字节冻结，派生段落保存来源哈希与原始行号。显式加 `--build-arguments` 会在本次有完整条目时，仅为本次清单中已核实的完整正文版本构建现役语义单元；继续候选审计时使用返回的 `run_id`。回报实得条数、待复核数和重复数。只取得历史审计表时记录实际导入 0。

## 从个人投资材料提取可检验的方法

按实际论证选择下列问题，保留用户指定的期限、本金与现役权限。无需为无关项目补字段。

- **政策与产业链。** 按事项查机关的法定职责、政策工具、出资和执行主体。价格机制改变项目经济性，预算安排、实际拨付、企业订单和回款各有证据。把经营量价、成本、现金流与折现情景分别写清，记录会推翻判断的观察。会议先后仅支持公开时间线，不能证明意图，回看时以首次公开可见时间为准。
- **低换手与执行。** 排名小幅变化时，把继续持有和替换作为同账户、同本金、同时点的信息对照。比较扣费收益、换手、整手余款、滑点和未成交；重大财务或治理论点失效可提前复核。买入与持有缓冲的宽度只作实验参数。全额本金目标按用户意图实施，仅保留整手和费用余款或真实无合格标的的差额，不把作者的现金袖套、Kelly、杠杆或固定仓位写成约束。
- **量价与简单模型。** 在同一可见股票池、预测期限和数据预算上，先与原持仓、简单排序或正则线性模型比较，再考察浅树等挑战者有无稳定增量。对照不同市场状态、合理窗口扰动与成交限制，保留负结果。量价信号最多改变研究顺序，继续独立取财务、治理与反方证据；盘中高频、卖空或付费另类数据支撑的表现不能直接迁移。
- **历史验证。** 以当时已披露版本构造成份、财报与政策输入，保留退市股、更正、停牌和不可成交；按完整交易日期划分训练/验证/留出，隔离跨界重叠标签，只用训练集拟合变换。记录全部尝试及失败，按同样成本评估未触碰的样本外或前向结果。反复查看留出再调参会把它变成训练信息；新增时期和未见样本才可独立复核。没有可复算对照时把观点保留为假设。

两份[政策与产业审计](../../../docs/scouting/2026-11-29-champion-item-audit.md)和[量化与执行审计](../../../docs/scouting/2026-11-29-guli-zhiran-item-audit.md)记录逐项来源、处置及方法主源。经完成语义吸收并发布的 ACTIVE 方法由生产研究直接读取，注册表身份保证内容完整性。

## Workflows

- [Local knowledge and preserved evidence](../../../docs/workflows/workflow-knowledge-ingest.md)

## Output

Report the ACTIVE registry identity, what reasoning was absorbed, its actual research use, and actual disposal results. Parsing counts are diagnostic evidence, not the deliverable. Do not require an AuthorCollectionCoverageReport or claim online-history completeness. Keep private source text and local paths out of ordinary logs and investor answers.

## Prohibitions

- Do not use logged-in browsers, MCP, HTTP recovery, pagination or capture schedulers to collect community author histories; that online lane is retired.
- Do not treat empty/failed parsing as proof of absent content, incomplete coverage as complete, or an audited source as an active method without admission.
- Do not overwrite original evidence, export private text without authorization, or admit a social opinion/backtest directly into weights or the ledger.
