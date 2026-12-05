# Portfolio & Holding Decision Architecture v1

> 状态：CURRENT｜更新日期：2026-12-05
> 边界：A 股 long-only 投研、组合研究、持仓复核和模拟交易建议。系统不提供真实券商执行。ETF 已有独立、effective-dated paper execution policy，仓库默认关闭，按其独立证券规则验收。
> 历史发布：v0.3.0 ETF 深度事实与独立 paper policy 扩展的 release baseline 为 `5567cab46195a5073a9bf5a4fc16acfe1ff35066`，annotated tag `v0.3.0` 不移动；v0.2.0 release baseline 为 `b776d0054b60d96f5c4da41b10926c1e583bc699`，tag `v0.2.0` 保持。

## 1. 目标

本架构闭合两条投资者自然语言链：

1. **计划买入 X 后补全组合**：当前组合 → 加入 X → 识别新增风险 → 风险缺口驱动候选 → 正式研究/准入 → 稳健组合 → 成本/no-trade band → 分散化/自然对冲准确分类。
2. **已有持仓后的加减仓/退出/调组合**：首次既成交易事实持久化 → 跨会话恢复 → 增量事件研究 → 单股 thesis/valuation + 组合风险双层裁决 → HOLD/ADD/TRIM/EXIT + target band → 后续持续监控。

本轮不建立第二套 Portfolio、Evidence、Monitor、Ledger 或用户状态事实源。

## 2. 事实源

### 2.1 外部真实账户事实

外部真实账户与模拟盘彻底分 lane。SQLite `external_account / external_account_event` 是真实账户事实的权威源：事件只追加、不覆写，按 `account_id` 隔离账户；`TRADE / CASH_* / SECURITY_TRANSFER_* / REVERSAL` 与 replacement 共同覆盖真实交易、现金、转托管/非交易过户和历史更正。`user_state/*.md` 只做人类可读投影或旧单账户兼容镜像，不得反向制造事实。

用户明确陈述已经发生的真实交易时：

```text
UserDeclaredTradeCapture
  → exact field validation + visible instrument identity
  → ValidatedExternalTradeImport
  → ExternalAccountEvent(default / TRADE)
  → paper-fill economic conflict guard
  → legacy LocalPortfolio compatibility projection refresh
  → external_accounts.md / portfolio.md (human-readable projections)
  → ExternalTradeImportReceipt
```

批量/多账户入口固定为 `CSV/JSON → raw ObjectStore → schema/timezone/account/secret/correction validation → ExternalAccountImportPreview → explicit confirm + source-hash recheck → 单一 SQLite transaction → append-only events → external_accounts.md`。preview 失败不写 batch/event；confirm 后整批成功或整批回滚。

硬边界：

- 完整字段为 market/security identity、BUY/SELL、quantity、price、actual occurred_at；
- 缺字段不得用当前价格或声明时间猜测；
- exact economic duplicate 幂等；
- 与 PAPER_FILL 的同一经济事实冲突时阻断双计；
- external-account event 永不写 SQLite paper ledger，也不保存券商密码、Token、Cookie 或 API key；
- 更正只能引用同账户目标，历史行永不 UPDATE/DELETE；同批 correction 即使排在 target 前，也按依赖拓扑安全插入；
- 旧 `trades.md` 的 `IMPORT` 可显式幂等迁移到 `default`，`PAPER_FILL` 永远留在 paper lane；legacy Markdown 刷新失败时 canonical event 仍成立，重试只补投影。

`ExternalAccountProjection` 按账户确定性回放 cash-known/cash、持仓数量与平均成本，多账户不会互串；`UserPortfolioSnapshot` 继续冻结默认持仓研究边界、最近 review 与 open orders。外部现金尚未形成账户事件时 `cash_known=false`，不推断 NAV。

未来一次性或按月入金保存为版本化 `ExternalAccountInflowPlan`；计划金额不进入实际现金或可买资金，只有独立、已确认的经济事件改变账户事实。发生时间保留 EXACT/DATE_ONLY/MONTH_ONLY/UNKNOWN 精度，不能把日期不明补成精确成交时刻。成交数量与价格确定毛额；净额、费用、冻结现金和可卖数量按实际声明核对。缺费用或结算事实时保留相应 pending，不把未知费用填零。

可买与可取现金分别投影。股票卖出后的默认可取时点按已登记权威交易日日历确定下一交易时段；券商已明确的有效可取时间优先，日历/结算依据缺失时保留待定，不用自然日加一。公开账户陈述入口形成原有 `ExternalAccountOperationReceipt`；组合研究读取账户快照，不向 paper ledger 写真实成交。

迁移 `0082_external_account_projection_watermarks.sql` 在同一 SQLite 提交中为每个账户事件分配单调 commit_seq，并保存各人类投影的水位。投影提交前冻结 intent cutoff，文件替换与数据库确认之间中断可按既有事件重建；较早快照不能覆盖较新的账户/持仓投影。重试只补投影，不追加重复经济事实；人类 Markdown 从不成为反向修账的事实源。


### 2.2 模拟交易

SQLite paper ledger 继续唯一拥有 simulated account/order/fill/position/T+1/corporate-action application。proposal/order 都不等于 position，只有 replay fill 改变持仓。

PaperOperation/PaperReplay 按 instrument-specific policy 路由。STOCK 继续使用既有规则；ETF 只在目标证券存在有效 `ETFInstrumentExecutionRule`、`execution_enabled=true`、费用仍满足 confirmation gate，并经过既有 prepare/人工确认链时才允许模拟。ETF lot/tick/limit/fee/settlement 在订单准备时冻结到 binding；缺规则、过期、费用不确定或 execution 关闭均 fail closed。只有确认订单后的 fill/replay fill 改变持仓。

卖出冻结、reservation、position recovery 必须按 canonical instrument identity（`market:symbol`）匹配，不能只按 6 位代码查持仓；例如 XSHG:600519 不得被 XSHE:600519 的卖单占用。`instrument_type` 不作为 `paper_position_identity` 的数据库主键，而是由正式 Reference 解析并冻结在每笔 `paper_order_rule_binding`，STOCK/ETF 的 lot/tick/fee/settlement 因而仍必须按订单绑定分别执行、不得串用。ETF 订单/成交价格采用 milli-yuan 精度，跨会话 LocalPortfolio 恢复和投影也必须保留该精度；只有面向 fen 的最终展示/汇总边界才允许确定性舍入，禁止在持仓平均成本恢复时先截断为股票 0.01 元精度。

## 3. PIT 公司行动调整研究序列

执行价格仍使用原始未复权行情。组合统计新增本地派生 gross total-return research series：

```text
immutable DAILY_UNADJUSTED
 + visible CorporateActionObservation
 + status == TERMS_VERIFIED
 + available_to_system_at <= as_of
 → TotalReturnResearchSeries
```

ex-date 的单股经济财富按正式条款计算：

`close_ex * (1 + stock_ratio) + gross_cash_per_share`

由此链式构造研究序列。全研究配置优先使用完整覆盖窗口、条款已核实且在计算时可见的公司行动，以及沪深 300 全收益指数 H00300。总收益资料不足时，服务保存首次尝试的报告，使用原始收盘价和沪深 300 价格指数 000300 重新计算，写明 `PRICE_ONLY`、`PRICE_ONLY_FALLBACK` 与原报告引用。若只有基准缺失，仍计算能够由持仓自身收益支持的指标。

### 3.1 数值边界与既有报告

`src/astock/portfolio/analytics.py` 的风险序列是每日固定权重研究收益，未分配现金按零收益计算，并非真实账户净值。最大回撤的峰值从初始净值 1 开始；初始值不作为额外的日收益/CDaR/VaR/年化样本。连续两日 -10% 对应最大回撤 19%；50% 风险资产加50%零收益现金时，对应 9.75%。

`constrain_scores` 同时满足请求目标总暴露、单股和分组上限；约束下不可分配的部分保留现金。混合正分/零分时零分不补权；全零（含既有负分裁剪后的全零）保留原等权回退策略。非有限分数/边界拒绝，有限负分仍裁为零；巨大有限分数按比例缩放以避免溢出。此修复不新增 allocator 或业务政策。

算法版本由本次 Git revision/源码 hash 定位；报告自身仍绑定其 metrics/proposals 和输入身份。旧风险/权重报告不覆盖、不原位改数，需要时用修复后的代码重新计算，生成对应内容的新 report_id 并重新评估受影响结论。定向数值不变量及下游 proposal 回归证明这些已修边界，不代表全量风险指标、策略收益或正式 DSR/PBO 已获验证。

### 3.2 连续交易日、多窗口与风险归因

全研究配置按各自交易所的开市日历取相邻收盘价，默认输出最近 60、主要 250、敏感性 500 个交易日的风险估计。每个窗口保留起止日期、实际有效 1D 收益数、与基准成功配对数、ES 真实尾部个数及输入版本哈希。停牌或行情缺失使相邻日收益缺失。报告另列跨缺口涨跌和交易日跨度。缺口两端的总涨跌不会当作单日收益，路径不连续时复利收益、最大回撤和 CDaR 留空。风险资产按名义配置权重每日固定再平衡，剩余现金贡献零收益。

波动与历史 ES 使用所有持仓在同日具备有效收益的样本。ES 取经验 5% 分位数及以下样本的平均损失，并保留边界并列值。β 和跟踪误差另取与基准的交集。每对股票的普通相关性使用该对股票的共同有效日期，随数值记录其样本量。用户明确限制两股相关性时，组合审计绑定 250 日窗口、报告和冻结来源哈希。来源不足的指标显示缺口。

市场下跌条件用匹配口径的基准日收益严格低于冻结阈值来选取。报告留存实际日期、条件平均组合收益、全仓同跌次数、条件配对相关及样本数。组合条件样本少于 5 日带不稳定标记。各资产有符号风险贡献按权重乘协方差边际贡献再除以组合方差计算，负值表示该资产在该窗口减少组合方差。历史压力区段另列各自的有效样本。固定指数冲击使用 β 线性敏感度，最大单一持仓冲击使用该股名义权重。这两项均为给定情景的损益估算。

每个组合使用总资金作为共同分母。固定权重比较须同时冻结持仓、日期边界、汇总算法、股票序列和基准版本。回溯重构分别记录数据实际可得时间与计算时间，历史回执通过原始对象哈希复核。

## 4. 组合迁移核心

现有四个 allocator 保持不变：

- `EQUAL_WEIGHT_CONSTRAINED` — 生产比较基准；
- `INVERSE_VOLATILITY`；
- `HIERARCHICAL_RISK`；
- `SHRINKAGE_MIN_VARIANCE` — Ledoit-Wolf covariance。

现有 `PortfolioTransitionRequest / PortfolioTransitionReport`，将静态 target 变成 current-to-target transition：

```text
PortfolioAnalysisReport (CURRENT)
 + PortfolioConstructionReport (formal admitted target)
 + PortfolioIntentProfile
 + current quantities / optional NAV
 + implementation costs
 + instrument trading-unit rules
 + optional evidence-bound ETF overlay
 → CURRENT / ANCHOR_ONLY / TARGET
 → PortfolioRiskGap
 → PositionTargetBand
 → turnover / cost / warnings
```

所有正式股票 target 仍由 `PortfolioConstructionReport` 的 Committee-approved candidates 提供；PortfolioDecision 不接收 Candidate/ResearchSeed 直接变权重。

有实际账户上下文的实施比较在同一账户修订、持仓、报价、NAV、可买资金和费用口径下比较“不交易、仅用新钱、卖出后替换”。`transaction_cost_penalty` 与 `minimum_objective_improvement` 控制同一成本后目标，不把卖出本身记成收益，也不让每个分支各自消耗全部现金。支持一笔卖出衔接多个买入及整数交易单位；可执行的已确认卖出收入进入对应方案资金，未知成交不能预支。

超过硬风险上限时仍尝试当前允许的部分降险。T+1、可卖数量等导致不能一次降到目标时，报告本次可做数量、剩余超额与下次复评条件，不把整个方案静默提前终止。

部分降险只接受净卖款为正的纯卖出，并采用同一报价、协方差和限额计算三组超额：A为原持仓与原NAV，B为原持仓与扣除候选真实费用后的NAV，C为候选持仓与同一费后NAV。所有维度须满足C≤B，且至少一项C<A。手续费引起不可售腿被动越限时，真实C仍进入残余披露；卖出对冲腿引起C>B则拒绝该候选。剩余超额为零的候选仍须重新通过完整普通校验，才可标为RESEARCH_PROJECTED，其余可行部分降险保持PARTIAL_RISK_REDUCTION。该结果没有交易执行权限。影子预算的毛买入限额、净风险增加空间和新开仓金额上限分别约束；轮换并非只能使用净新增额度。影子预算的来源与启用边界见 [市场状态控制](market-regime-control-v1.md)，现役默认全额部署合格标的的策略不由这些比较自动改变。


## 5. Target band 与 no-trade region

`portfolio-decision-v1` 配置维护 versioned band policy：

- minimum/maximum band；
- unverified-cost wider band；
- cost-to-band multiplier；
- volatility widening；
- material weight threshold。

目标不是强制回到点权重。当前 weight 落在 `[target_lower, target_upper]` 时保持 HOLD。只有越界或正式事件/硬约束要求动作时，才进入 ADD/TRIM/EXIT 候选。

Full Research 将资金 \(B\) 分配给经济准入后符合显式约束的候选。冻结报价为 \(p_i\)，合法股数为 \(q_i\)。持仓名义权重 \(w_i=p_i q_i/B\)，现金权重为扣除名义金额、逐申报费用及预计滑点后余款除以 \(B\)。共同参照席位数 \(K=\min(候选数, 请求上限)\)。少于 \(K\) 只的组合用零补齐，零合格候选返回空仓和空备选。

同一名册全部组合按以下距离与等权目标比较。各持仓权重按降序记为 \(w_{(j)}\)，\(c\) 为现金权重。

$$
D_{\mathrm{full}}=\sqrt{\sum_{j=1}^{K}(w_{(j)}-1/K)^2+c^2}
$$

搜索比较证券子集、合法数量和余款补仓，按有效日期、市场、板块的最小申报量、步长和上限拆单并逐笔估费。正式入选解须满足冻结的资金、费用、滑点及显式约束，并证明在既有持仓股数均不减少的条件下，不存在合法的单股或多股同步增加方案。这是分量意义的最大合法可投，符合条件的组合仍可有不同余款。已找到可行数量但未能在预算内完成极大性验证的方案单独保留，不作为已验证入选解。

新配置使用 `full-investment-discrete-selection-v2`，在已验证候选中严格按复算的 \(D_{\mathrm{full}}^2\) 升序选择；距离平方完全相同时，依次比较较低的费用后余款、按证券标识排序的证券与股数序列。v2审计中的 `absolute_distance_tolerance` 为0。最高名义投入方案在已验证候选中独立保留为对照，不代替上述选择顺序。历史 `full-investment-discrete-selection-v1` 回执仍按冻结的绝对距离容差、较高名义投入、较低费用加滑点及稳定证券股数序列回放；新封存须使用当前版本，不用v2重新排名或改写历史名单。

连续现金目标针对最终入选证券，以可投资总额度为起点等额分配，并按单股上限及行业内等额分配后的行业上限收缩、再分配余额。结果保存在 `selected_target_budgets`，逐仓同步保存为 `sizing.budget_before_rounding`，并标记 `budget_basis="PRE_ROUNDING_CASH_TARGET"`。它表示取整与余款补仓前的现金目标；实际含费用、滑点的支出可以偏离该目标，仍须通过合法申报、总资金恒等式和显式约束检查。封存与回放按同一入选名册和冻结上限重算连续目标，分别核对目标预算、名义权重及含费资金占比，不用实际取整金额回填连续目标。

审计保存共同资金、经济合格名册、冻结报价和规则、搜索预算及覆盖、已验证备选中的最高名义投入对照、最高最小申报成本子集，以及各证券含股／不含股的已验证对照索引。回放复核备选的现金恒等式、费用、距离、指针、归属和对应版本排序。子集、数量向量和搜索时间均有界；结果只声称“本次找到的最佳已验证可行方案”，`global_optimality_claim=false`，不声称全局最小L2距离或全局最高部署。非空合格名册下未找到已验证解保留为搜索未完成，不能据此认定全部候选经济上不可投资。风险、Kelly与入场状态仍作为研究诊断，用户明确的集中度、因子和相关性限制继续参与可行性检查。

数量转换以委托增量为基准。股票组合目标带、Full Research 同次配置的首笔及拆单和确认后的 paper 限价委托共用 `configs/paper_trading_rules.yaml` 的板块、日期和申报数量规则。当前规则表覆盖 2026-07-06 起的普通股票，未覆盖的板块或日期不给出精确数量。沪深主板和创业板按 100 股递增，卖出可一次处理完整零股部分。科创板至少 200 股、北交所至少 100 股，均以 1 股递增；持仓不足最低量时可一次卖清。限价单上限分别为主板/北交所 100 万、科创板 10 万、创业板 30 万。市价申报上限单独定义；paper 仍只受理现役支持的订单类型。历史确认单按原冻结合同回放，新单校验订单绑定的规则对象、交易日、板块、数量单位和精度。北交所价格舍入证据及 ETF 独立执行开关继续沿用原边界。

研究实施以交易前 NAV 计算持仓/目标偏差和换手。现金使用账户可用余额，T+1 可卖量和证券身份通过同一快照获得；账户有在途委托时不出新数量，避免把已占用的现金或股份再次分配。对单笔单向调整，按分计的最低佣金、过户费、卖出印花税与已核实的全包成本估计取较高值，避免重复扣费。目标带默认选最近可达端点。`PortfolioTransitionRequest.compare_milp=true` 在相同候选、目标带和用户约束上比较 SciPy/HiGHS 的整数方案，最小化总目标权重绝对误差加一次实施成本占 NAV 比重；时间、节点、相对 gap 预算在 `configs/portfolio_decision.yaml`，线程预算为 1。返回的股票数量还需逐项复验交易格点、费用现金、风险分组、个股、换手和组合风险。仅采纳复核通过且优于启发式的解，或在启发式不可行时采用复核通过的解。无可行投影时保留原因；求解状态、gap、可行性、目标值、选用方法与耗时存于实施评估，研究投影不会下单。

**有界实施对照的工程结果（2026-11-29）。** 回执 `20261128T174951Z-e03684a8` 使用 `tests/unit/test_portfolio_implementation.py::inputs` 的隔离 SQLite/CAS、20 万元 NAV 和两个相同的 10% 点目标。两臂只改变 `compare_milp`；逐一校验冻结请求、注册记录和 CAS 字节，并确认完整来源集合的差异仅为两份已核验的实验请求。其余来源、账户版本及上下文相同。各臂预热一次后交替执行 10 组 AB 与 10 组 BA，各 20 个测量；全部经济字段稳定，数量、费用、现金与约束复核通过。

| 工程夹具结果 | 现役启发式 | 启发式加可选 MILP |
|---|---:|---:|
| 每个证券的投影数量 | 1900 股 | 2000 股 |
| 两个证券对点目标的总绝对偏差 | 1.0 个百分点 | 0 |
| 预计一次实施费用 | 30 元 | 32 元 |
| 费用后现金 | 161970 元 | 159968 元 |
| 完整 transition P50/P95 | 123.5/126.4 ms | 137.1/138.6 ms |

MILP 求解调用的 P50/P95 为 1.77/2.11 ms，状态为 OPTIMAL、gap 为 0；完整 transition 的计时包含临时研究报告登记，不等于纯求解器耗时。两臂在同一进程按 A、B 顺序的首次调用分别为 209.4、152.4 ms，不能当作独立冷启动对照。分位数使用 `(N-1)q` 线性插值。该结果只证明固定工程场景可改善点目标贴合，同时提高费用及开销，不证明投资收益或普遍风险改善。默认启发式与目标带保留，MILP 对照默认关闭，工程夹具不写真实账户或模拟成交。

数量依据见 [上交所交易规则](https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml)、[上交所零股说明](https://www.sse.com.cn/lawandrules/guide/stock/jyglywznylc/tz/c/c_20230209_5716007.shtml)、[深交所交易规则](https://docs.static.szse.cn/www/lawrules/rule/trade/W020260424690713155663.pdf)、[北交所交易规则](https://www.bse.cn/jygl_list/200028217.html)。

## 6. 对冲治理

类型固定为：

- `DIVERSIFICATION`：组合风险改善但没有指定风险抵消权威；
- `NATURAL_HEDGE`：经济机制 + PIT 数据 + 压力期证明指定风险改善达到版本阈值，同时已验证往返实施成本不超过独立成本上限；风险指标与费用不做跨量纲相减；
- `EXPLICIT_HEDGE`：当前系统不准入；
- `UNPROVEN`：证据不足或目标风险不支持。

`HedgeEffectivenessRequest` 不接受调用方自行宣称有效性作为正式结果。`PortfolioDecisionService.evaluate_hedge()` 使用当前 portfolio 的 PIT returns 和候选工具 returns 重新计算：

- normal correlation；
- worst-tail stress correlation；
- 指定 risk metric 加入前/后；
- gross risk reduction；
- verified round-trip implementation cost (bps) 与独立成本可接受门；
- gross risk reduction（同一风险指标前后相对改善，不和费用跨量纲相减）；
- basis/model risk codes。

当前 deterministic 指标支持：

- `REDUCE_MARKET_BETA`；
- `REDUCE_VOLATILITY`；
- `DIVERSIFY`；
- `REDUCE_CONCENTRATION`。

`REDUCE_INDUSTRY_EXPOSURE / PROTECT_SCENARIO` 在缺 typed factor/scenario shock 合同时保持 `UNPROVEN`，不能用相关性代替。

即使 ETF 形成 `NATURAL_HEDGE`，当前 long-only system 也不会生成 `EXPLICIT_HEDGE`。融券、股指期货、期权、margin、inverse/leveraged execution 均不在本版本。

## 7. ETF 深度事实与独立模拟执行合同

新增：

- `InstrumentType.ETF / FUND / INDEX` 的产品身份与基础分类；
- `ETFProductProfile` / `FundProductProfile` / `IndexProductProfile`：分别冻结 ETF、非 ETF 基金与指数的官方身份和低频产品事实；ETF profile 额外保存 tracking benchmark、费率、规模/份额与交易规则；
- `ETFResearchMetrics`：同一 `as_of` 的平均日成交额、年化波动、tracking error 与费率视图，并冻结行情/产品/策略 lineage；
- `ETFNavSighting` / `ETFMarketPriceSighting` / `ETFPremiumDiscountValuation`：分别冻结 NAV/iNAV、市场价以及基于 iNAV 的溢折价，全部带真实 `as_of`、`available_to_system_at` 与 artifact/hash provenance；
- `ProductConstituentSnapshot`：冻结 ETF/FUND/INDEX 的 PIT 成分与权重，并区分 COMPLETE/PARTIAL 覆盖语义；
- `InstrumentTradingUnitRule`、`ETFCategory`、`SettlementCycle`；
- migration `0066` 与 `configs/etf_paper_trading_rules.yaml`：精确 instrument + effective date 的 ETF execution policy，独立保存 lot/tick/price-limit/fee/settlement；
- EastMoney/Sina intraday capability 对 ETF request 的显式声明；
- official `PRIMARY_OFFICIAL_WEB` source artifact/hash 与 source-time gate；
- target portfolio supplemental ETF overlay；
- hedge-effectiveness evaluation。

产品/NAV/iNAV 等正式值必须来自具备 PIT、source-time 与不可变 artifact/hash 的已准入产品事实；缺 NAV/iNAV 时不得计算伪溢折价，VERIFIED 级产品缺关键字段直接 fail closed。当前仓库对 ETF paper execution **默认关闭**；只有显式开启且目标证券存在当时有效的精确规则时，PaperOperation/PaperReplay 才消费独立 ETF binding。primary-market creation/redemption 继续不在模拟执行范围；关闭 execution 不影响只读 ETF 研究、组合补全或 hedge evaluation。

## 8. 持仓事件与动作

`HoldingReviewRequest` 新增：

- `event_severity`；
- `portfolio_effect_codes`；
- typed `HoldingTargetBandInput`。

事件类型：

- `THESIS_INVALIDATING`；
- `THESIS_WEAKENING`；
- `THESIS_STRENGTHENING`；
- `VALUATION_ONLY`；
- `PORTFOLIO_RISK_ONLY`；
- `TEMPORARY_NOISE`；
- `UNVERIFIED_LEAD`。

硬规则：

- `UNVERIFIED_LEAD` 只能 REVIEW；
- material thesis/valuation severity 必须有本轮 evidence；
- legacy rule-triggered ADD 仍要求**ADD rule 自身**绑定 evidence；
- new event/target-band ADD 至少要求新增正式 evidence；
- unresolved conflict / invalidated evidence 继续优先 REVIEW；
- `PORTFOLIO_RISK_ONLY` 可以在 thesis unchanged 的情况下 TRIM。

`HoldingReviewPack / PositionActionProposal` 现在携带 current quantity/weight、target band、target quantity range、implementation cost、portfolio effects、preconditions、reversal conditions 和 event severity。

风险关注项沿现有 Catalyst Registry、监控服务和调度器分两层执行。第一层按冻结规则检查证据版本、时间窗和复评到期，无新证据或到期事项时不调用 LLM；实际触发后仅重算受影响研究模块，复用已取得的原件。原件更正、重大事项与期限到达分别保留触发身份，失败重试沿同一版本去重。

研究观察列表与账户持仓的 `position_scope` 分开。后者绑定 ACTUAL/PAPER lane、账户、证券及持仓 episode，关闭的旧 episode 不继续推动新的仓位动作。迁移 `0081_catalyst_monitor_scope.sql` 保留既有 rowid 次序，并以规则输入哈希区分同一时点的真实修订；同一规则版本重放不制造新复评。关注项覆盖与明确失效条件沿完整研究合同检查，不把轮询次数当作研究质量。宿主真实唤醒、取证、复评至送达仍须实际运行回执，软件场景验证不代替这项启用证据。


## 9. Skill / Workflow 路由

新增跨 Skill Workflow：

- `workflow-portfolio-transition-and-hedging.md`；
- `workflow-holding-rebalance-decision.md`。

更新 canonical Skills：

- `$portfolio-manager`：planned anchor、risk gap、target transition、hedge semantics；
- `$holding-monitor`：same-turn trade persistence、incremental event/portfolio action；
- `$continuous-investment-monitor`：material event → holding + batched portfolio delta；
- `$astock-research-orchestrator`：明确区分 planned-purchase portfolio completion 与 held-position rebalance review。

Broad stock complements 仍从证明过的 A-share Universe/Research Team 中发现，不通过 Web/news 手选股票。ETF 只有已注册 official product profile 可以进入评估。

## 10. 外部方法依据与采用边界

- Markowitz (1952), *Portfolio Selection*: 协方差与分散化；不采用噪声均值驱动的无约束优化。
- Ledoit & Wolf (2004), shrinkage covariance: 继续用于生产 minimum-variance challenger。
- DeMiguel, Garlappi & Uppal (2009), *Optimal Versus Naive Diversification*: 支持保留受约束等权作为稳健比较基准。
- Davis & Norman (1990), transaction-cost portfolio selection: 支持 no-trade region/目标带设计。
- Almgren & Chriss (2001), optimal execution: 采用实施成本/流动性思想，不建立自动执行器。
- CFA Institute 2026 Asset Allocation: 用户目标、风险承受、期限、流动性和交易成本先于优化器。
- SSE trading rules / ETF official guidance: 工具特定交易单位、价格单位和结算必须正式版本化；本版本不把 ETF 套入 A 股股票 paper mechanics。

## 11. 永久安全边界

- no real broker connector/order；
- 当前活动合同没有真实券商执行能力；
- portfolio/hedge/holding report 不直接写 paper ledger；
- Candidate/ResearchSeed 不能直接产生 portfolio weight；
- Web/Search 不证明 Universe、连续行情、negative proof 或 hedge effectiveness；正式 ETF 产品/机制 capture 还必须满足 `observed_at <= as_of`；
- verified industry taxonomy 尚未落地时，显式用户行业上限不能被 caller-supplied risk group 冒充，transition 会 fail closed；
- ETF NAV/iNAV 未进入正式 PIT reference 前，不输出正式折溢价；
- 用户成本价不替代 valuation；
- 新闻 sentiment 不直接产生 position action；
- unknown cash/NAV/risk tolerance remains unknown；
- explicit hedge/short/futures/options remain unavailable until a separate fully specified instrument/margin/settlement/ledger project is admitted。

### 成交已提交后的投影重试

默认账户的外部成交先沿正式事务提交或识别同一事件，再刷新兼容交易和持仓文件。重复声明仍重试尚未完成的派生投影；若交易文件已有该成交而持仓文件落后，复用已记录交易进行重建。外部声明导入者在同一账户数据库的独立写事务内串行处理这一步，范围限定于采用该路径的调用者。可读文件写入实际账户工作区，配置项目根仅用于加载配置。外部账户Markdown继续消费pending/applied水位，防止旧快照覆盖较新展示；其他账户和工作区分别保留自己的事件及文件。
