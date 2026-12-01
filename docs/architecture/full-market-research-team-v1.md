# 全市场专业投研团队工作流与正式荐股治理 v1

> 状态：RELEASED（软件实现提交 `7bb7288`；External Dependency Resilience v0.1.0 安全门增强已正式发布）
>
> 初始日期：2026-08-24；现行合同更新：2026-11-29
>
> 适用范围：AStockMultiAgent 当前主线；默认运行入口为 ChatGPT/Codex Chat 会话唤醒，不依赖后台常驻 LLM 服务。
>
> 核心边界：本方案只提升研究、筛选、审查和模拟交易前置判断的专业性与可审计性；当前活动合同没有真实券商执行能力或权限字段。

## 1. 本轮问题与根因

2026-08-24 的一次“帮我看看有什么好买的股？”真实运行暴露出三个系统级问题：

1. 全市场 Research Seed 获取失败后，顶层会话仍自行挑选三只股票继续分析，属于 **fail-open 候选补位**；
2. 三只股票只完成了当前资料采集和 Web 补证，没有跑完项目已经具备的机构级基本面链，却仍被渲染为正式买入排序；
3. Repo 中存在多个专业 Skill 和确定性研究模块，但当时没有一条不可绕过的“宏观 → 行业 → 盲筛 → 公司深研 → Bull/Bear → Review → Committee → Portfolio → FullResearchInputReadiness → Mandatory Research DAG → RecommendationResearchReceipt → Publication Gate”全市场编排合同。

因此，本轮目标不是用“运行至少 30/60 分钟”伪装深度，而是把**必须完成的研究工作量、独立性和证据门槛写成机器可校验合同**。任务可并行，所以耗时不是质量标准；完成度、独立视角、证据质量、估值闭环和 fail-closed 才是。

## 2. 外部方案调研与取舍

### 2.1 专业投研流程

CFA Institute 的 2026 Equity Valuation reading 将估值过程概括为：理解业务 → 预测经营 → 选择适当估值方法 → 将预测转化为估值 → 用于建议与结论；其 top-down 预测明确从宏观预测进入行业，再进入公司。Industry and Competitive Analysis 又要求先定义行业边界，再分析行业规模/增长/盈利、市场份额、竞争结构（Porter Five Forces）及 PESTLE 外部驱动，并判断公司增长究竟来自宏观/行业 Beta 还是公司 Alpha。

本项目取舍：

- 把 Macro Regime 与 Sector Comparison 升格为全市场荐股的正式前置层；
- 保留项目既有 `IndustryProfile / CompanyEconomics / DriverTree / Forecast / Valuation` 作为公司层 canonical 主链；
- Macro 不直接产出 BUY，只提供情景、风险溢价和行业传导假设。

参考：
- https://www.cfainstitute.org/insights/professional-learning/refresher-readings/2026/equity-valuation-applications-and-processes
- https://www.cfainstitute.org/insights/professional-learning/refresher-readings/2026/industry-and-competitive-analysis
- https://www.cfainstitute.org/programs/cfa-program/candidate-resources/practical-skills-modules/practical-macro

### 2.2 多 Agent 编排

OpenAI Agents SDK 将多 Agent orchestration 区分为 LLM 自主编排和代码编排，并支持 manager/agents-as-tools、handoff、guardrails 和 tracing。Anthropic 的 Building Effective Agents 强调：确定流程优先使用 composable workflow；独立子任务和多视角判断适合并行；高价值复杂输出适合 evaluator-optimizer 反复审查。

本项目取舍：

- **默认代码编排 DAG，不让一个顶层模型自行决定哪些硬门可以跳过**；
- LLM 只在角色内部做开放式研究；确定性 Python 决定任务依赖、证据门、完成状态和推荐权限；
- Bull 与 Bear 必须彼此独立，Reviewer 必须在二者完成后工作；
- 每个角色输出结构化结果并留下独立上下文标识；
- 当前 Chat-only 环境默认 `CHAT_ORCHESTRATED`，将任务图交给 ChatGPT/Codex 逐角色执行并登记结果；未来若显式配置 API，可在不改合同的情况下增加 `AGENT_RUNTIME` 执行器。

参考：
- https://openai.github.io/openai-agents-python/multi_agent/
- https://openai.github.io/openai-agents-python/handoffs/
- https://openai.github.io/openai-agents-python/guardrails/
- https://www.anthropic.com/engineering/building-effective-agents

### 2.3 金融多 Agent 前沿实现

TradingAgents 采用 Fundamental / Sentiment / Technical / Trader / Risk / Portfolio 等角色，并使用 Bull/Bear research debate；其 2026-07 v0.3.1 进一步补入 look-ahead filtering、graph-router crash safety、graph-shape-aware checkpoint resume、LLM retry budget，此前版本已具备 structured outputs、persistent decision log、verified data-access contract 与 CI gate。FinRobot 强调金融 Agent、定量/数据层、LLMOps/DataOps 与多源金融数据的分层，并在 Equity Research 路径中采用多专业 Agent、财务预测、DCF、peer comparison 与专业报告生成。Microsoft RD-Agent(Q) 展示了 factor/model 协同迭代的 data-centric quant multi-agent 研究范式；Qlib 则提供松耦合的数据、workflow、模型、回测、风险、组合与执行研究基础设施。

本项目不整体引入 TradingAgents/LangGraph/FinRobot，原因是：

- 当前系统已经有完整 PIT、ObjectStore、Financial Integrity、Institutional Fundamental、Committee、Portfolio 和模拟账本；
- 直接引入会形成第二套事实源和第二套交易权限；
- 当前主要交互入口没有独立 API key 常驻服务。

本项目只吸收其**角色分工、正反方辩论、checkpoint/restart、structured result 和数据访问合同**，继续让 AStock 的确定性内核掌握事实、数学、PIT、门禁和账本。

参考：
- https://github.com/TauricResearch/TradingAgents
- https://github.com/AI4Finance-Foundation/FinRobot

### 2.4 AI 治理与测试

NIST AI RMF / GenAI Profile 强调将可信度与风险管理纳入设计、开发、使用和评估全生命周期，并用 Govern / Map / Measure / Manage 建立可重复治理。

本项目取舍：正式推荐权限必须来自机器可审计的 Recommendation Readiness Gate；普通 Agent 文本不能覆盖该状态。

参考：
- https://www.nist.gov/itl/ai-risk-management-framework
- https://airc.nist.gov/airmf-resources/airmf/

### 2.5 轻薄办公本运行约束

用户常在 HP ProBook 450 G8 一类轻薄办公本上运行系统，因此不能用高端工作站作为前提。DuckDB 官方建议内存受限环境限制线程；复杂 workload 实际常需约 1–4 GB/线程，SSD/NVMe 更适合 out-of-core。SQLite WAL 允许 reader 与 writer 并发，但仍是单 writer 语义。

本项目取舍：

- 启动时动态侦测 CPU/RAM，选择 LOW_RESOURCE / STANDARD / HIGH_RESOURCE；
- 轻薄本默认 2 个 provider worker、2 个逻辑 Agent worker、2 个 DuckDB thread、最多 2 家公司同时深研；
- 网络 I/O 可小规模并行，CPU/内存密集工作严格限并发；
- 不新增 Redis/Kafka/Temporal/常驻 Agent 服务；继续 SQLite + ObjectStore + Parquet + checkpoint；
- 不新增强制 GPU 依赖。

参考：
- https://duckdb.org/docs/lts/guides/performance/environment
- https://duckdb.org/docs/lts/guides/performance/my_workload_is_slow
- https://www.sqlite.org/wal.html

## 3. 运行模式：按需现抓，不依赖后台预同步

### 3.1 明确撤销“必须后台 Persistent Market Master”的前提

当前产品事实是：ChatGPT/Codex Chat 收到用户消息后才唤醒研究工作。正式荐股不得依赖“昨晚一定已经自动同步”的假设。

所以本轮使用 **On-Demand Acquisition**：

1. 用户发起全市场荐股；
2. 同一研究 run 内并行获取 XSHG / XSHE / BJSE 当前 Universe；
3. 同时抓宏观/政策/市场风险材料；
4. 每个 raw response 仍立即进入 ObjectStore，形成同一 run 的不可变 session cache；
5. 后续 Candidate、行业分析、公司深研复用本轮快照，不重复抓同一数据；
6. provider 失败时在本轮预算内切换 allowlisted fallback / authoritative Web；
7. 若全市场 Universe 仍无法证明，正式荐股 **fail closed**，不允许人工脑补候选。

默认自动解决总预算提升到最多 7200 秒；这只是上限，不要求人为等待。只要所有硬门提前完成即可提前结束。

### 3.2 提速策略

- XSHG / XSHE / BJSE Universe I/O 并行，但按硬件预算限制在 2–3 workers；
- 宏观、政策、流动性/风险三个角色并行；
- Candidate 先做低成本 blind scan，再只对有限候选抓昂贵财务/公告/行业证据；
- 同一公司 Fundamental / Financial Integrity / Catalyst / Market Context 在证据冻结后安全并行；
- Bull/Bear 并行，Reviewer 等待二者；
- 只在 shortlist 收敛后运行估值/Committee；
- 全部任务可 checkpoint，崩溃后只恢复未完成节点。

### 3.3 2026-09-10 三市场 Universe 韧性加固

本轮重新核验交易所公开入口后，正式 denominator 固定遵循“交易所定义证券全集、行情源只提供 numerator”的职责分离：上交所股票列表 `https://www.sse.com.cn/assortment/stock/list/share/`、深交所股票/上市公司目录 `https://www.szse.cn/market/stock/company/`、北交所股票列表 `https://www.bse.cn/nq/listedcompany.html` 继续作为三市场首选权威主表。运行时代码通过各自 official adapter 把真实抓取响应冻结进 ObjectStore，再形成 `UniverseCoverageProof`；Web 页面本身只用于来源核验，不绕过结构化快照和 PIT。

行情 numerator 不再只依赖 EastMoney/Sina。同一官方 master 的精确 symbol set 可以驱动 Tencent Finance batch quote 作为第三独立 family；现场验证可同时返回 SH/SZ/BJ 报价。但 Tencent quote 没有被提升为 `PRIMARY_OFFICIAL`，也没有资格自行声明“全市场完整”：它只提供价格、成交额、换手率、流通市值等研究种子字段。官方 master 临时失败时可有界尝试声明 `FULL_UNIVERSE` 的 secondary master 维持 observation/research，但其 authority 保持 `SECONDARY_SELF_REPORTED`，即使覆盖率 100% 也只能 `ENGINEERING_HIGH_COVERAGE`，不能打开正式荐股门。

路由顺序因此分为两层：**denominator：SSE/SZSE/BSE official → complete secondary master；numerator：EastMoney/Sina full snapshot → official-master-driven Tencent batch quote**。每个 provider/market 都受既有 cache、circuit breaker、retry budget 和 ObjectStore lineage 约束；任何 partial、重复代码、跨市场代码、无法核实 denominator、未来时间或对象 hash 失败均 fail closed，不通过降低 99.5% 阈值求绿。

## 4. P0：Full Research 上游输入必须 fail closed

### 4.1 Full Research Input Readiness Gate

以下检查全部 PASS 才允许 `full_research_input_ready=true`；该上游报告不暴露正式荐股授权字段，也不拥有 Publication 权威：

1. `UNIVERSE_COVERAGE`
2. `MACRO_REGIME`
3. `SECTOR_COMPARISON`
4. `BLIND_CANDIDATE_SCAN`
5. `INDUSTRY_PROFILE`
6. `COMPANY_ECONOMICS`
7. `FINANCIAL_INTEGRITY`
8. `DRIVER_TREE`
9. `FORECAST_BULL_BASE_BEAR`
10. `VALUATION`
11. `MARKET_PRICE_ANCHOR`
12. `CATALYST_RISK`
13. `BULL_CASE`
14. `BEAR_CASE`
15. `INDEPENDENT_REVIEW`
16. `COMMITTEE`
17. `PORTFOLIO_CONSTRUCTION`
18. `TEAM_DAG_COMPLETE`

缺任何一个：只能输出 `OBSERVATION_ONLY`，并阻断进入 Full Research 后续推荐构建。Role 文本或自报布尔值不能独立证明 readiness：Universe 必须绑定一个 ObjectStore 可验证的 typed `ResearchSeedReport`，且其 `UniverseCoverageProof` 对 XSHG / XSHE / BJSE 均达到 `OFFICIAL_DENOMINATOR_RECONCILED`；每个市场的分母来源、分子、差异、版本、可得时间、Snapshot/Object 哈希必须与该 Seed Report 的冻结输入精确一致。二级源自报 100% 或只有 `ENGINEERING_HIGH_COVERAGE` 时只允许继续 observation/research discovery。Financial 必须绑定同公司的可验证 `FinancialIntegrityEvidencePack` 和 `FinancialQualityAssessment`。CURRENT 新配置可使用完整原生包，或符合 [财务工作流](../workflows/workflow-financial-integrity.md) 的低风险部分覆盖复核：核心金额完整、无实质警报/冲突/veto，原缺口逐项对应官方原件与财务角色的定性会计判断；保留原包状态，不把部分数据改写为完整。完成该复核可用定性估值继续同一 DAG；财务研究未完成时仍不能输出精确估值。正式证券、价格与仓位的发布权只属于最终 `RecommendationResearchReceipt + Publication Gate`。

### 4.2 Candidate fail-open 禁止

- Seed/Candidate 本身永远没有推荐权；
- `research-seeds --live` 得到 0 个有效 market seed 或无法证明 Universe 时，不允许聊天 Agent 手工挑股票接着跑正式荐股；
- Web 搜索只能修复证据缺口，不能绕过 Universe/Candidate lineage；
- 若用户明确点名股票，允许进入单公司研究，但它不能被伪装成“全市场最优”。

### 4.3 Same-request 投资终局门

用户提出荐股、投资组合推荐、买入/卖出判断或持仓处置时，顶层请求统一规范化为 `FULL_RESEARCH_RECOMMENDATION`；Seed/Candidate/Acquisition/Team/Committee/Portfolio 都只是同一请求里的内部阶段。`InvestmentRequestClosurePolicy` 读取 canonical `CapabilityExecutionPlan + CapabilityCoverageReceipt`，而最终 `FULL_RESEARCH_GATE` 必须消费已经闭合的 Mandatory Research DAG 和不可变 `RecommendationResearchReceipt`。任一 REQUIRED capability 或 Mandatory Research 节点未通过，都保持 `investment_conclusion_blocked=true`。

公共层不允许“先给半份分析，再告诉用户下一步可以跑财报/行业/估值/多空/仓位”。完成全链与 Publication Gate 后才允许正式投资结论。未完成时分别记录公开路线实际耗尽、资源预算耗尽、真实宿主中断或取消、明确私有输入缺口，保存已核验证据与未完成依赖；预算耗尽不证明公开路线耗尽，公开缺口不产生私人材料义务。明确私有缺口仅影响其依赖分支，不要求先做无效公共检索，其余独立工作在有效预算内继续。任何状态均不授予真实券商订单权限。

## 5. P1：投研团队 DAG

### 5.1 全市场路径

```text
CIO / Research Manager
├─ Macro Agent ───────────────┐
├─ Policy Agent ──────────────┤
├─ Liquidity & Risk Agent ────┤ Stage 1
└─ Universe Acquisition ──────┘
                ↓
Blind Market Candidate Scan ── Stage 2
                ↓
Sector / Industry Comparison ─ Stage 3
                ↓
Bounded Shortlist
   ├─ Fundamental Agent ──────┐
   ├─ Financial Integrity ────┤
   ├─ Catalyst / Disclosure ──┤ Stage 4 fan-out / company
   └─ Market Context ─────────┘
                ↓
Valuation Agent ────────────── Stage 5
                ↓
   ┌────────────┴────────────┐
Bull Analyst              Bear Analyst   Stage 6 (independent)
   └────────────┬────────────┘
             Reviewer                    Stage 7
                ↓
             Committee                   Stage 8
                ↓
          Portfolio Manager              Stage 9
                ↓
     Recommendation Readiness Gate       Stage 10
```

### 5.2 独立性

- Bull 与 Bear 不得读取彼此的草稿；只读相同冻结 evidence/model bundle；
- Reviewer 只在 Bull/Bear 均完成后运行；
- Committee 只读冻结结果，不联网补证；
- Portfolio 只能使用 Committee 已批准的标的；
- 每个任务必须登记 `independent_context_id`，防止“同一段草稿复制成多个 Agent”。

### 5.3 当前两种执行后端

**CHAT_ORCHESTRATED（默认，当前可用）**

- Python 创建持久 DAG 和任务状态；
- ChatGPT/Codex 根据任务图逐角色执行；
- 每个角色以独立 task result 登记；
- Python 检查 dependency、独立上下文和 gate；
- 不依赖后台 LLM daemon。

在 `research-team-status` 返回的 `role_contexts` 中选择就绪节点，执行
`research-team-task-context PLAN_ID TASK_ID`。稳定部分默认返回该角色的方法路径、策略版本和 Schema 名称；首次需要全文时加 `--include-method`。
任务部分列出本节点及其直接依赖。依赖必须沿 checkpoint → 已登记结果 → 已登记输出验证到同一计划和任务。
角色可以引用共同证据，多空各自持有独立上下文。证据窗口返回原始摘录、字符范围、来源定位、对象哈希、
事实状态与总覆盖。长摘录默认展示首尾；按 `--evidence-id ID --offset N` 顺序展开，按 `--page N`
继续当前输出窗口的证据页。所有页码从零开始。初始窗口限制输出摘要和成员 ID 的数量，对应的 `output_count`、`member_count` 及下一页指针提示覆盖范围。用 `--output-page N` 查看其他前置输出。带 `--output-artifact-id ID` 可以直达一个已绑定输出，`--member-page N` 继续列出其成员。用 `--member-artifact-id ID --offset N` 查看已绑定成员原文。展开仅返回所选窗口，不重发方法或任务说明。全文仍由原 ObjectStore 持有。任务状态及展开命令均不授予发布权限。

`research-team-role-output` 和 `research-team-task-result` 对单一 Markdown JSON 外框作无损剥离，
随后调用原输入 Schema 与领域验证器。失败返回 `REVIEW_REQUIRED`、字段和原因。数值、身份、会计关系、
单位和期间需回到原件核查。既有验证证明继续绑定工件 ID、对象哈希、验证器、策略、身份范围和事实状态哈希。
Reviewer 可在现有回调提交 `role-review-v1`，给出事实、计算、推断、预测或观点及理由；
YES/NO 需冻结来源，CONFLICTED 需不同来源，UNKNOWN 和 NOT_APPLICABLE 列明原因。回调沿用已保留的
operation/input 身份。损坏的结构化输入保留原操作供纠正提交；旧文本回调继续可读。状态查询预览争议，显式领取或分派时才登记 Reviewer 原件。未解决分歧保留给现有 Review 和 Publication Gate。

`research-current-continuation-status` 的 handoff 从原请求 checkpoint、传输预算和 scheduler 代次读取。
没有实际绑定的 lease、generation 或预算为 null。只读交接不续期或重置尝试数。请求跟踪仅在宿主或供应商实报时
保存缓存读取 token；缺失按 UNKNOWN 计。原生 Stop 观测仍归 WP-69。

**AGENT_RUNTIME（可选扩展）**

- 只有未来用户显式配置 API/本地模型执行器后才启用；
- 可接 OpenAI Agents SDK / 其他兼容 runner；
- 必须复用相同任务图、FullResearchInputReadiness、Mandatory Research DAG、RecommendationResearchReceipt 与 Publication Gate；
- 不得形成第二套事实源或账本。

## 6. P2：行业公平、Skill Edge 与专业覆盖

### 6.1 删除作者 Skill 占比门槛

用户明确要求删除：

> `Skill 占该作者全部 Skill ≥ 1.5%`

私有 Skill 的覆盖数量与占比只作诊断，不是通用研究或推荐的前置条件。现役运行按需消费 audited active registry；未经方法与证据审计的作者条目不能凭数量取得知识权威。

### 6.2 Blind Scan 与 Expert Overlay 分离

正式候选发现必须先保留不依赖私有 Skill 的 blind market tranche，再允许 Expert Skill 作为 overlay：

- Blind tranche 由统一市场/质量条件产生；
- Expert overlay 只能增加研究优先级，不得创造 BUY；
- Expert seed 必须仍满足市场 Universe / 流动性 / 市值等基础资格；
- blind tranche 在版本化总预算内优先保留；当前预算与增量扩池只由现役配置定义，不在文档复制另一套固定数量；
- 现役方法发现只接收带当前 registry/method-contract 证据的 VerifiedDiscoverySeedRelease；泛化作者热度、关键词命中和旧视觉 overlay 不能成为候选来源。

### 6.3 行业分析能力与私有 Edge 分离

新增内部 `Industry Research Archetype Registry`，覆盖主要一级行业研究框架。它不是“官方申万/GICS 分类”的冒充，而是项目自己的研究模板。每个模板定义：

- 核心经营驱动；
- 行业结构问题；
- 关键 KPI；
- 常用估值方法；
- 主要会计/周期/监管风险；
- 必做反证问题。

私有 Skill 只决定额外 Edge，不决定系统能不能分析该行业。

### 6.4 Coverage 四维度

每个正式公司研究记录四个独立覆盖维度：

- Universal Research Coverage
- Industry Specialist Coverage
- Private Skill Coverage
- Evidence Coverage

Private Skill Coverage 低时：降低 Edge 置信度/增加行业研究预算，但不把通用研究能力判为不可用。已实现 `research-coverage-score`：Universal / Industry / Evidence 默认最低分别为 90 / 80 / 90；Private Skill Coverage 明确为 edge-only，即使为 0 也不得单独阻断一个基础研究充分的标的。

Coverage 报告只描述“研究覆盖是否足够”，不自行产生 BUY 权限；正式荐股仍必须通过完整 Recommendation Readiness Gate。

## 7. 轻薄本自适应预算

资源档由现役硬件检测和 versioned research policy 决定 provider、逻辑Agent、DuckDB及同时深研数。具体默认值从配置读取；研究池预算、单轮深研预算与最终证券数量是不同概念。最终数量由本轮需求、合格供给、资金和风险共同决定，不用资源档的公司数量凑组合。

## 8. 数据权威性

正式公司事实仍优先：

1. 交易所 / 监管 / 法定披露平台；
2. 发行人 IR；
3. 已审计/正式财报；
4. 结构化二级源只作定位与交叉；
5. 新闻/社区只作 lead。

A 股公告优先入口包括上海证券交易所最新公告和巨潮资讯。当前按需模式允许本轮 Web 补证，但补证材料必须回写不可变 evidence/snapshot lineage 后才能改变正式事实。

参考：
- https://www.sse.com.cn/disclosure/listedinfo/announcement/
- https://www.cninfo.com.cn/

## 9. 验证与历史证据

当前实现按受影响路径选择 unit/integration/negative 与静态依赖检查；软件完成、真实宿主观测、数据源资格与自然前向样本分别记录，最新结论见根目录 `进度验收.md`。Source/identity/financial arithmetic/ledger/Publication 不变量保留；可选指标缺失只影响依赖分支，不增加相邻重复门禁。

2026-08-24 的软件发布基线为 `7bb7288`，其测试与人工跳过项保存在该 Git 版本；External Dependency Resilience v0.1.0 基线为 `c764e842d3eb1922bc206b7f3cffdd9759c8f1cc`。这些历史通过数不代表当前树复测，故当前文档不继续复制旧任务清单和旧测试总数。

## 10. 当前状态的读取

团队任务/游标由现有 StateStore 和 Artifact Registry 读取；未完成开发只在 `planning/work_packages_v1.yaml` 与 `开发计划.md` 保留。原生宿主未产生真实指令加载/执行轨迹时，只能报告未观测；安装文件或进程存在不能代替运行验证。

## 11. External Dependency Resilience 现行集成校正

- `coverage_ratio >= 99.5%` 只保留为工程高覆盖门。正式 FULL 还必须有 typed `UniverseCoverageProof`，并对 XSHG / XSHE / BJSE 三个市场逐一达到 `OFFICIAL_DENOMINATOR_RECONCILED`；二级源自报分母即使达到 100% 也只能形成 `ENGINEERING_HIGH_COVERAGE`。旧 row floor 仍只抓明显截断。PARTIAL 或工程高覆盖 Universe 都可继续 observation/research discovery，但不能形成全市场正式推荐。
- `UNIVERSE_COVERAGE` 由 typed `ResearchSeedReport` 派生，`FINANCIAL_INTEGRITY` 由 typed `FinancialIntegrityEvidencePack` 派生；任意 Role 文本、自报 check 或错误 artifact type 都不能提升 gate。
- CNINFO、交易所 exact-item、secondary financial 的降级链遵循 typed official lineage。Official Web exact-item 只恢复已知报告，不证明 exhaustive enumeration；原生 PARTIAL 不自行升级，完成上述官方原件会计复核后可沿同一 DAG 作定性估值及准入判断。
- Provider health/breaker 按 capability 隔离；EastMoney 5m 的真实 NETWORK 失败不污染 Sina 5m 的 HEALTHY 状态，也不允许聊天 Agent手工补位成为正式候选。
- 2026-08-27 的真实 CNINFO、官方日历、5m fallback 与组合故障注入证据由对应 Git/Release 历史和 durable run `lr_mtb4gekw_ff5540ff05d2` 保留；这些增强已随 External Dependency Resilience v0.1.0 通过独立冻结树与远端 Release 门，target 为 `c764e842d3eb1922bc206b7f3cffdd9759c8f1cc`，且不改写 `7bb7288` 的历史发布身份。

## 12. 机构研究的经营、估值与复盘合同

### 冻结假设与经营勾稽

`DriverInputValue` 与现有 Claim/Evidence/DriverTree 共同记录变量、单位、预测期间、来源、认识类型和适用范围。`verification` 承载上下界、失效条件、下一验证事件/日期和反证；反证必须属于冻结证据集合。未来输入只接受预测、估值假设或管理层表述，不能标成已观察事实。旧工件可读；旧输入未声明单位时从同一 DriverTree 取得，不能转换成另一个口径。

`OperatingReconciliation` 用同期间同单位的总额、分项和显式抵销复核分部收入、现金转换或维持/成长资本开支拆分。未提供明细保留信息缺口，不用零补全。量价、份额、费用、营运资本等变量继续使用已有算术 DriverTree；加减的单位须一致，FCFF 的金额单位须一致、税率和利润率须为比例。行业方法沿用既有 operating FCFF、financial residual income、asset NAV、pre-profit scenario，不把银行/保险强行套用工业企业现金流。

FCFF 仍由 Python 复算：`EBIT × (1 − tax) + D&A − capex − Δworking_capital`。DCF 与企业价值口径 mid-cycle 的股东价值桥必须显式给出净债务、现金之外的非经营资产、少数股东权益、其他优先索取权与完全稀释股数；零值需要明确的依据说明，净债务不再默认零。现金已在净债务中处理，不能在非经营资产中重复加回。正常化指标和倍数以相同 `ENTERPRISE` 或 `PARENT_EQUITY` 口径配对：EBITDA×EV/EBITDA只做一次企业到股权桥接，归母净利润×PE直接得到归母股权价值，不再扣一次净债务；只给一侧或两侧口径冲突须修正。旧工件未声明这两个字段时继续按原企业价值合同解释，省略新字段保持旧hash。股权专用方法不凭空构造企业价值。DCF 使用一致的年度现金流和自估值日期起的 ACT/365F 折现时间，季度流量不能作为年度流量直接进入永续估值。

依据：[Damodaran 财务度量定义](https://pages.stern.nyu.edu/~adamodar/New_Home_Page/definitions.html)、[每股价值调整](https://pages.stern.nyu.edu/adamodar/New_Home_Page/littlebook/valuepershare.htm)、[企业现金流估值讲义](https://pages.stern.nyu.edu/adamodar/pdfiles/eqnotes/packet2b.pdf)。具体口径以本项目 schema、数据单位与复算测试为准，不将这些通用讲义视为某家公司事实证据。

### 预期差与敏感性

`InstitutionalDecisionContextDraft.sampled_forecast_artifact_ids` 按需消费已登记的 `SampledForecastAggregate`，核对证券、可见时间、财年、指标和单位；只有 DriverTree 显式输出同口径 EPS 才与采样 EPS 比较，不能用 FCFF/收入替代。记录样本数、机构数、上游来源组及聚合对象 hash；缺口输出 NOT_COMPARABLE，不影响无关结论。券商样本、管理层指引、系统假设和价格隐含预期分别保留，样本均值不是全市场共识。

`driver_sensitivity_requests` 在同一冻结基础情景中改变一个经营输入，重新计算受影响期间的经营图及每股价值。逆向求解使用有界网格与括区间，区分无括区间、多括区间、边界值和平坦不可识别；数值解仅说明被检查区间的局部情况，不证明全局唯一。没有市场价格锚时仍能给敏感性，但不给市场隐含结论。下一验证事件、反向情景与失效信号继续通过原 DecisionContext/Catalyst/持仓复核记录，不另造观点引擎或赋予模型概率配权权限。

当前新增资本的定性准入由 `committee-rules-v4` 核验。估值角色以最近已收盘的同证券报价和已注册输入计算 `PricePressureAnchor`。历史倍数比较使用该证券此前的正值有效样本；同业比较使用注册行业同业组在同一交易日的可比口径。条件价等于当前价格乘以参照倍数与当前倍数之比，假设每股分母保持不变。样本、剔除数、原始来源和股数口径随估值保存。历史中位数只定义一个倍数情景。使用模型压力情景时应绑定已有预测估值。

独立 Bear 指出具体锚点的经济假设和价格变化幅度。Committee 的 `PriceAdmissionReasoning` 绑定该攻击，说明当前价格要求、采纳或驳回反证的理由及何时重估。缺少该论证的定性新增资本提案降为观察。已冻结的旧规则仍按原版本回放。经营监控条件可以作为新版本登记在同一公司的决策上下文，保留来源对象和前版上下文。

年度 FCFF 采用 WACC 折现。有可核终值投入资本回报率时，稳定期的再投资率取永续增长率与投入资本回报率之比，下一期 FCFF 由正常化税后经营利润扣除该再投资额。同一假设进入敏感性和反向求解。

### 前提修订与成熟评价

`research-forecast-revision-impact` 是只读影响分析；`research-forecast-invalidate` 是显式前提失效动作。后者沿注册输入 hash 和现有公司检查点仅将受影响的当前 Forecast、Valuation、FundamentalModelBundle、DecisionContext 标记 SUPERSEDED。旧对象不改写，历史 audit 仍可读取；新研究不能重用已失效输入，无关的 Industry/Company/DriverTree 继续复用。输出同时给出现有 HoldingReview 所需的 changed_claim_ids / invalidated_evidence_ids，不新增依赖数据库或后台调度器。

当前输入是否仍可使用由同一 `require_active_institutional_inputs` 祖先检查决定：自动 resolver 同时检查 head 状态，显式 ID、实际 runtime 读取、当前 Committee plan/decide 和正式输出读取均复核失效祖先。正式 verifier 在命中已有成功缓存前也执行此检查，不能从不可变 payload 的旧 READY 值继承当前有效性。新的 head 写入继续在原事务中检查祖先；失效的非 head 版本同样不可复用。历史 runtime/committee audit、旧引用读取与预测 outcome 仍读取原始对象，不因当前前提失效而抹去历史。

`research-forecast-outcome` 从冻结 Forecast/DriverTree 和正式财报认证 reader 取得实际值，只评价同公司、年度、合并口径、单位可转换且实际已公开的期间。尚未成熟、先有实际值后作预测或指标口径不匹配时不计算成功率。输出点误差、相对误差、情景范围覆盖和事前来源；Bull/Base/Bear 范围不冒充校准概率区间。建议价格参考、策略费用后回放、账户账本表现仍是三种独立口径。可选 QuantStats 本轮不加入：现有投影/manifest 已有归属，尚无新增只读展示收益证据，不能用另一报表依赖掩盖净收益来源缺口。

接口和负例：`research/institutional.py`、`research/fundamental_analytics.py`、`research/outcome_feedback.py`、`schemas/institutional_research.py`、`tests/unit/test_institutional_driver_contracts.py`。验收结果只在本轮稳定输入验证后记录。



## 13. 政策范围与复核回调续接

全市场政策研究发生在候选公司确定之前。PolicyRegimeProfile 可省略 company_id，以真实表示没有单一发行人的政策范围；序列化时不添加空公司字段。公司研究计划仍由现役任务解析器核验 profile.company_id 与 plan.company_id 相等，市场档案不能替代公司档案。任何 CASH_RECEIPT_OBSERVED 事件仍要求明确公司，原有同措施、同日期、validated FACT、原件及已复核引用校验继续适用。政策公告、监管实施或尚未到账的研究可保留条件性传导，不将已到账证明强加于所有政策研究。

可选争议复核回调同时支持旧版自然语言与显式结构化报告。普通方括号标题、编号引文、Markdown 链接、一般代码围栏及正文讨论 schema_version 均可作为文本；明确 JSON 对象、独立 JSON 数组或显式 json 围栏进入严格结构验证。无效结构、未冻结来源及与已完成回复冲突的重放继续拒绝。校验失败不改写已领取的 reservation；同 operation/input_hash 修正后可完成，相同已完成回调重放返回原回执。该恢复不重新领取一次模型生成，不扩大冻结输入和发布权限。

全市场既有冻结计划的 policy 就绪标签可为空，但提交仍须有真正的 PolicyRegimeProfile 成员与已绑定证据。错误类型可在同一任务修正；可观察性分开处理。正式原件支持的前提仍可对应未来效果未知；公开政策事实缺失则填 `missing_public_facts`，注册入口返回 `PUBLIC_FACT_MISSING` 及当前计划的 `web-tool-run` 请求，补入官方原件 Evidence 后重交原任务。研究员按地域、文件发布日期和原文记载解释 `responsibilities`，同一机构可以在同一措施承担多项职能。财社〔2026〕59号第五、八、十、十一条分别约束建议分配、预算下达、采购及支付，不能据此推认特定供应商收入。[财政部原文](https://sbs.mof.gov.cn/zhengcefabu/202605/t20260520_3990284.htm)。公司任务显式False保留。实现复用本次提交已解析的对象，不新增全局必需标签，不使旧计划永远缺键。

宏观政策方法同时考虑经营与资产定价通道。复用 PolicyMeasure/Event 记录执行机关、权限、适用资格与资金条件，IndustryResearchOutcome 的 TransmissionLink / OperatingDependency 记录量、价、成本、瓶颈，以及融资成本、折现率和汇率；DriverInputValue.verification 承接范围、反证和下一核验点。利好现金流与抬升折现率可以并存，未知时滞保留未知。FCFF 不含融资利息，不能同时在其现金流和WACC重复计量同一影响。

设备更新贴息录制案例区分2024年再贷款支持前提与2026年取消该前提，并分别保留签发、公开和生效日期；追溯生效不代表过去已经可知，公告也不代表公司实际到账。依据：[财政部2024通知](https://www.mof.gov.cn/jrttts/202406/t20240626_3937996.htm)、[财政部2026通知](https://jrs.mof.gov.cn/zhengcefabu/phjr/202601/t20260119_3982162.htm)、[ECB传导机制](https://www.ecb.europa.eu/mopo/intro/transmission/html/index.en.html)、[CFA价格与企业价值倍数](https://www.cfainstitute.org/insights/professional-learning/refresher-readings/2026/market-based-valuation-price-enterprise-value-multiples)。

具体逐篇取舍和未具原件的知识准入边界见[架构评审](../scouting/2026-11-29-agent-architecture-review.md)，软件回归不冒称线上提前退出率或投资收益改善。
