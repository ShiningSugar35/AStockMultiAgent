---
name: portfolio-manager
description: Evaluate portfolio risk, complete a planned purchase with complementary assets, assess evidence-bound hedge candidates, and build cost-aware A-share portfolio transitions only from formally admitted research. Use for portfolio review, allocation, diversification, hedging, risk contribution, current holdings, or requests to combine a recommended stock with other assets.
---

# 组合构建、风险互补与迁移

1. **先恢复真实用户态**。若 paper account 存在，先 `local-portfolio-sync-paper`；随后读取 `local-portfolio-status`、`portfolio-local-snapshot` 与 `continuous-monitor-status`。未成交订单不是持仓。外部既成交易以 append-only external-account event 为事实源，`trades.md` 只是兼容投影，SQLite paper ledger 只拥有模拟订单/成交事实。
2. Existing paper-portfolio diagnostics remain available through `portfolio-paper-evaluate`; a `RESEARCH_READY` Candidate still has **no** portfolio-weight authority until the formal company/Committee chain closes.
3. 区分两类任务：
   - **已有组合复核**：从当前持仓、现金约束和最近 review 分析集中度、相关性、beta/因子、回撤、CVaR/CDaR、流动性、实施成本和压力情景。
   - **计划买入 X 后补全组合**：先确认 X 的 current 正式研究仍可用，再比较 `CURRENT → ANCHOR_ONLY → TARGET`。先回答“加入 X 会新增什么风险”，再寻找互补资产，不要先列股票再事后解释。
4. 组合参数以本轮冻结的请求为准。宿主从任意口语提取本次用于配置的新增资金，按人民币元写入 `metadata.portfolio_assumptions.capital_rmb`；市值和股价不进入本金字段。本轮明确的年化参考值写入同一合同。本金仅在本轮省略时沿用同账户可验证历史，仍缺时用策略默认10万元。年化目标只接受本轮明确值，未提为空。由宿主语义识别组合数量：上限写入 `InvestorRequestEnvelope.recommendation_count`，最低数量写入 `recommendation_minimum_count`，请求模型统一冻结到现有数量合同。“不超过4只”为 count=4、minimum=0，不要求凑满；明确恰好数量则二者相同。未提数量省略，只有上下文确实不能消歧时才询问。股数与标的数分别识别。风险和资金约束不能因目标收益而放宽，规划本金不得冒充可用现金。
5. 对当前持仓或 planned anchor 运行 `portfolio-evaluate`/既有正式研究链，使用公司行动调整后的 PIT 研究收益序列做组合风险；原始未复权价格仍只用于真实成交/数量换算。不要用除权跳变制造虚假相关或回撤。
6. **风险缺口驱动候选**：根据 concentration / market beta / industry / factor / cycle / liquidity / scenario 等 gap 定义候选特征。股票候选只能从可证明 Universe → ResearchSeed/Candidate → `$company-deep-research`/Research Team 进入，最终成员仍必须是 current Committee/Classification 允许的正式组合候选。Web/新闻可以解释风险机制或核验事实，不能临时手选股票替代 Universe lineage。
7. 在已登记请求下用 `research-seeds-promote --research-request-id` 按整笔可用规划本金及真实申报单位核对可负担性，复用已核实行情和板块规则；不得先将本金除以上限只数，再据此排除本可由更少标的承接的候选。对正式合格标的按可用规划本金配置，分数凯利和技术状态用于说明风险。数量要求按冻结的上下限解释；供给少于上限时将余款继续配置给可承接的合格标的，按真实申报步长和费用核对最终现金。
8. 使用既有四个 allocator 比较稳健目标：`EQUAL_WEIGHT_CONSTRAINED`（生产基准）、inverse volatility（`INVERSE_VOLATILITY`）、hierarchical risk（`HIERARCHICAL_RISK`）、Ledoit-Wolf shrinkage minimum variance（`SHRINKAGE_MIN_VARIANCE`）。没有 prospective 证据前不得把复杂模型升级为默认，也不得用 LLM 直接给精确 expected return 做无约束 Max-Sharpe。
9. 使用 `portfolio-transition` 把“目标组合”转换成“从当前组合应该怎么走”：报告目标权重带、现金、换手、风险变化、交易成本、流动性、交易单位和 binding constraints。以整笔规划本金为本次配置目标。只有一只正式合格供给时也按可承接的全部金额计算，Kelly、波动、EntryQuality 与价格位置用于说明风险。默认一次配置，单笔申报上限要求拆单时列出同次配置的全部委托数量。只有显式限制、申报单位、执行费用或无合格供给留下现金；不得让技术状态把 REJECT/WATCH 变成 BUY，也不得把“离高点远”当低估值。目标是区间，不是必须即时回到一个点；处于 no-trade band 的小偏离保持 HOLD。
10. **严格区分分散化与对冲**：
   - `DIVERSIFICATION`：降低非系统性/组合风险，不声称抵消指定风险；
   - `NATURAL_HEDGE`：经济机制 + PIT 历史 + 压力期 + 已验证成本共同证明指定风险净下降；
   - `EXPLICIT_HEDGE`：当前 long-only 股票/ETF 工具链尚未准入，不得输出已实现显式对冲。
   仅凭低/负相关不得称为 hedge。
11. 对 ETF 只允许使用已注册、具官方产品 lineage 的 `ETFProductProfile`，并先用 `portfolio-etf-metrics` 冻结同一 `as_of` 的成交额、波动、tracking error 与费率诊断，再运行 `portfolio-hedge-evaluate`。ETF 研究与组合评估可用；paper order/replay 只有在独立 `ETFInstrumentExecutionRule` 对目标证券和当前日期有效、`execution_enabled=true`、费用/lot/tick/limit/settlement 完整且经过既有确认/replay 链时才可模拟，仓库默认关闭。融券、期货、期权、杠杆/反向工具不在当前系统能力内。若缺正式 ETF profile 或成本/机制证据，只能称“互补配置/分散化候选”。
12. 正式 `NATURAL_HEDGE` 必须由 `HedgeEffectivenessReport` 复算：至少比较正常期和压力期相关/敏感度、指定风险加入前后、风险改善阈值、独立的已验证成本上限和基差/模型风险；风险指标与费用不得跨量纲相减。调用方自行填写“降低 20% 风险”没有对冲权威。
13. 组合提案只读：不得写 paper ledger、不得把 proposal 当订单、不得把订单当 fill。若用户选择模拟执行，另走现有确认/订单/replay 流程；真实券商执行始终不存在。
14. 当 `$astock-research-orchestrator` 因 `FULL_RESEARCH_RECOMMENDATION` 路由到本 Skill 时，本 Skill 是同一用户请求的必需内部阶段，不得只给“可进一步做组合优化”的建议。必须在所有正式入选标的深研完成后生成受约束的目标权重/风险预算、集中度与相关性诊断、入场/迁移区间及退出/失效条件，并把结果交回 Mandatory Research DAG；只有最终 `RecommendationResearchReceipt + Publication Gate` 才拥有公共投资建议发布权。缺真实 NAV/现金时使用明确标注的模型组合假设并允许保留现金，不得伪造真实账户事实；只有资本、价格与交易单位具备有效证据时才生成具体股数。

## Workflows

- [`docs/workflows/workflow-portfolio-transition-and-hedging.md`](../../../docs/workflows/workflow-portfolio-transition-and-hedging.md)
- [`docs/workflows/workflow-portfolio-construction.md`](../../../docs/workflows/workflow-portfolio-construction.md)
- [`docs/workflows/workflow-holding-rebalance-decision.md`](../../../docs/workflows/workflow-holding-rebalance-decision.md)
- [`docs/workflows/workflow-holding-monitoring.md`](../../../docs/workflows/workflow-holding-monitoring.md)

## Stable command compatibility

Use `uv run astock portfolio-paper-evaluate` / `portfolio-evaluate` / `portfolio-construct` for the existing base reports, then `uv run astock portfolio-complement-screen`, `portfolio-hedge-evaluate`, or `portfolio-transition` only when the new task requires them.

## Output

计划买入后的组合补全：**当前/仅买 X/目标组合差异 → 入选标的与目标区间 → 风险改善和代价 → 最大失效条件**。已有组合：**总体风险一句话 → 最需要处理的 1–3 个暴露/持仓 → HOLD/ADD/TRIM/EXIT 或组合联动 → 下一复核条件**。只解释真正影响决策的指标；CVaR 等术语首次出现时用一句普通话解释。

## Prohibitions

- Do not turn a Candidate/ResearchSeed directly into a portfolio weight.
- Do not call a low-correlation stock an explicit hedge.
- Do not invent cash, NAV, risk tolerance, expected return, industry labels, ETF product facts or transaction costs.
- Do not optimize around a company `REJECT / WATCH / NEEDS_INFO` or stale formal result.
- Do not force small drift back to an exact point target when it remains inside the no-trade band.
- Do not claim ETF paper execution is generally enabled: it is default-off and requires a valid independent instrument rule plus the existing confirmation/replay chain. Shorting, futures, options, margin and real-broker execution remain unavailable.
- Do not create or send a real brokerage order.
