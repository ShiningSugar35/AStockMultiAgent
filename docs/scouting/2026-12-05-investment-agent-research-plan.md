# 2026-12-05 投资方法、Agent实践与个人投资体验研究

> 性质：已完成的选型研究与后续验收依据，非新功能验收。研究日期：2026-12-05（Asia/Shanghai）。
> 开发任务唯一入口：[开发计划](../../开发计划.md) WP-112—116；机器顺序：[工作包索引](../../planning/work_packages_v1.yaml)。现役边界和已有失败仍见[最近验收](../../进度验收.md)。
> 本轮由root与三位GPT-6.2 Astra并行核查投资项目、Agent架构、用户需求/多模态/评测；root集成并复核主源，唯一writer只修改本轮文档。没有安装上游运行栈、修改业务代码、自动吸收知识或改变生产策略。

## 1. 研究依据与结论边界

先读AGENTS、README、开发计划、进度验收、机器索引、文档导航及相关架构/工作流/实现，再查官方项目、源代码、原始投资文献、论文、厂商工程分享和社区缺陷。读取时HEAD为249f848，工作区已有大量其他任务的代码变更；本研究反映所读工作区，不能冒充249f848纯提交的完整行为。关键文档读取SHA：AGENTS d1e6184c、原计划15ad6469、原验收23952201、原索引1d5e8d46。并行写入按SHA保护。

本轮选择三项互补资产：可追溯的投资方法卡、可审查的同行/财务工程、可独立反算的价格预期问题。可信指来源、实现和局限可核查，不代表成熟度相同或投资收益已经证明。文本蒸馏、人格提示和参数微调分开表述。没有找到足以支持“模仿巴菲特口吻即可改善A股选股”的证据。以下ADOPT均为有明确最小接点和关闭条件的计划；REJECT是本轮不引入，不留空适配器或开发WATCH。

### 1.1 已有能力不重复建设

- 既有问题DAG、独立多空、Reviewer/Committee、财务/治理/行业/估值、价格压力、组合和持续监控，继续拥有各自判断与权限。多个名人角色对同一材料投票不等于新增独立证据。
- 现有共享获取、owner/generation/lease、singleflight、请求预算及外部UNKNOWN处理；项目可观测的传输和SDK启动前预留共用预算，宿主及SDK内部真实发送仍按已覆盖范围计量，缺口由WP-104负责；不能靠再加框架解决。已成功兄弟分支可复用，外部结果未知不能盲重发。
- 既有ACTIVE方法、Serenity与专业Skill按需加载。1186条是2026-11-30已归档清点，不是本轮数据库复查；导入前必须对实际release逐项去重。
- 官方原件存储、原生PDF文本与页级选择性OCR、18个既有必需字段、正式财务认证及来源消费者均存在。私有书籍视觉流水线不因此拥有官方财报事实权。
- ResearchNarrativeBundle.fact_bindings、public_polish、ResponseGateway、MD/DOCX读回、业务矩阵68场景和15个recorded golden均已有。静态登记、录制测试、真实宿主答案和用户理解是不同证据层。
- WP-104/105仍欠真实宿主/SDK用量和原整请求验收；recorded回放131.269秒、发布28.478秒不等于真实HOT。原22,067,845ms请求与835,757ms发布事实保留，未归因部分不可事后补猜。WP-107共享回收/SQLite等工作在途，WP-108—111已覆盖风险复评、账户增量、三档风险预算和前向统计。
- 当前默认本金、全额部署合格标的、D1优先、无真实券商自动交易等现行合同不由本次选型改变；新风险预算尚未激活。当前事实和历史PIT两条口径保持。

## 2. 三个核心投资项目

| 项目与核对版本 | 实际性质/证据 | ADOPT的最小内容 | 明确不吸收 |
|---|---|---|---|
| finterm-ai/investment-skills，7235d3411601036cc79137fa0aec0d587f2c8e19；根MIT | 文本方法卡与原作索引；README称65卡/8模块。来源索引区分原作和传记等二手材料。不是训练权重，也无本系统收益验证 | 在实际方法库缺口中吸收所有者收益桥、增量资本回报、竞争机制、资本配置损害和证伪条件；回原作核对后经既有knowledge-methods-absorb去重 | 整套复制65卡、5—12卡硬配额、八段固定输出、人格模仿、宣传性处理token规模、把上游“不作荐股”范围误写成整个系统禁止投资判断 |
| AI4Finance-Foundation/FinRobot，6950e9a712ec76f382b7bc34c017077a742b6fad；根Apache-2.0 | 当前仓库区分V0/V1/V2，实际读取V2同行筛选源码和归属说明；可复算算子与叙事分工可审查。V2 skills/ATTRIBUTION称源自Anthropic，格式转换、内容未改并记MIT；不能据此称全部资产原创或统一许可 | 借竞争者身份与倍数可用性分离、财务单位/期间/主体一致性、EV到股权价值桥与可复算对照，接现IndustryResearchOutcome和估值链 | 新桌面/服务/Agent栈、外部供应商默认路径、固定市值/同行个数阈值、负P/E自动踢出全部产业研究、美国财税参数及单一维护capex近似 |
| Keenan-ux/implied-expectations，b6d5fce17ab7683357059597b154a3a592d53137；MIT | 所见历史3次提交的小型公开方法实现，源码与测试可读；增长/期限/利润率的条件反演。不是成熟投资平台，未执行上游程序、无独立收益证据 | 复用现ValuationPack与price_pressure，补“价格要求哪些经营条件”的输入生产、独立手算/前后向一致性、非单调/无解/多解的诚实解释 | 原端点求根器、历史平均ROIC替增量ROIC、加权平均股数替时点股数、固定税/折现/10年期限、银行保险通用FCFF、当前修订披露倒灌历史 |

选型依据分别见R01—R10。只做方法适配不需要导入对方运行依赖。未来实际复用文件时按固定版本核具体许可证和归属；FinRobot第三方技能说明与其上游当前许可证文本存在口径差异，未完成逐文件核对前不复制这些素材，本计划不以根许可证推定全部权利。

### 2.1 方法如何适配A股与个人中长线

**所有者收益与再投资。** 巴菲特1986年原信强调维持竞争地位所需的资本支出和必要营运资本，维护性投入本来就涉及估计。研究时应解释利润到可分配现金的桥，区分维持、增长、并购及营运资本；不能把EBITDA、CFO或折旧直接当所有者收益。投入与收益有时滞，ROIC历史平均值不自动代表新增投资机会。对产能扩张、研发资本化或渠道占款，使用发行人披露和敏感区间，别为打分造精确值。方法卡是提问和复核工具，不是固定财务阈值表。[R01、R02、R08、R10]

**同行与价值分配。** 公司竞争谁和适合拿谁的市盈率估值，是两个问题。FinRobot当前筛选已把极高正P/E成员与下游倍数中位数资格分开，但上游仍排除负P/E。A股产业研究应保留确实竞争、正在亏损扩产的对手；只限制其不适用倍数。业务、客户、地区、价值链、分部和周期位置由LLM结合证据判断，数值口径/去重/统计由Python核算；供应商分类只是线索。发行人经营身份与市场/股份类别、报价、股数、汇率口径分别核验；A/H异价不能任取一价乘全部股本。资本密集、消费、平台和金融企业不能通吃一套模板。政策研究再沿竞争强度和价值捕获追踪，政策发布、公司获单、收入确认、现金到账是不同事实。[R03—R05、R11]

**价格预期与行动。** 正向估值说明研究者假设下的价值；反向估值把今天的价格翻译为固定其他假设时需要的增速、利润率或竞争优势持续期。它适合追问“增长需要维持多久、下个财报观察什么”，也可作为买入前反证。多个假设组合可以解释同一个价格；报告应让读者知道改变哪个条件会改变结论。它不自动成为买卖信号、目标价或仓位覆盖层。[R06—R09]

### 2.2 独立数值反例：不能把开源实现当数学证明

root读取固定版model.py和solver.py，按公开公式独立计算，助理另外复核。上游明确期使用：收入乘增长、利润率和税后系数得到NOPAT，再按增长/增量资本回报确定再投资；终期使用相容永续值。此处只是算法反例，不是推荐参数或真实A股样本。

固定收入1000、营业利润率20%、税率25%、净债务0、股数100、10年明确期、折现10%、增量ROIC12%、终增2%、终期新增资本回报10%：

| 收入增长率 | 公式得到的每股价值 |
|---|---:|
| 0% | 15.115663 |
| 10% | 17.800000 |
| 20% | 19.877702 |
| 30.68918008% | 17.800000 |
| 40% | 4.809580 |
| 60% | -146.124639 |

增长提高同时带来资金需求，故这组参数下前向值不全域单调。同价17.80至少有10%与约30.69%两根。solver.py先看到60%端点低于目标就转求年限，会漏掉区间内已知有效解；上游特定ROIC参数的单调测试不足以证明全域单调。[R06、R07]

因此WP-113应沿既有模型先判经济适用性和有限搜索域，再辨单调区间、多根、切触根、无解或未穷尽。未经证明的有限扫描不能声称“全部解”或“无解”；精度/分段/迭代有界，失败时保留定性判断和已有前向估值。60%端点的负值也提醒不要把数学结果直接当可实现经营情景。现market_implied_growth_rate仅承载单值，只有已证唯一、增长对象（收入/利润、总额/每股）、期间和稀释口径均与研究侧相容才进入原标量预期差；稀释仅处理一次。多解、无解、未证穷尽或年限/利润率反演只作解释，不填0、不任取一根、不触发该新增标量调整。保留原有效诊断，沿调用方跳过新增消费或最小兼容状态，不给旧必填字段塞null。

### 2.3 被排除项目和独立校核材料

| 候选 | 决策与原因 | 保留的认识 |
|---|---|---|
| FinLoRA Buffett Agent | REJECT本轮微调/部署。教程是真LoRA，但其501题BERTScore主要测与参考回答的语言相似，作者也指出语气近似仍漏重要投资原则 | 不用“像巴菲特”或语言相似提升证明投研能力；未来若训练须有本项目冻结任务和资源证据，当前不登记任务。[R12] |
| ai-hedge-fund | REJECT整栈和新增名人席位。官方仍将其描述为教育性概念证明，当前运行/账本/研究角色与本项目重叠 | 可借反例/任务问题，不迁入第二套执行系统；旧教程与当前v2需区分。[R13] |
| TradingAgents | REJECT整栈。2026-12-05所见主分支为TypeScript CLI、Equity/Macro/Quant/Risk等角色，不能沿用旧Python多轮辩论博客描述当前架构 | 按需工具、角色分工、引用和续接在本项目已有；其宣传性能不作本机证明。[R14] |
| CapexGraph、额外巴菲特/段永平技能包 | REJECT整栈/角色包。行业图、原件链与持续监控和现Serenity/WP-108重复 | 独特原始案例可按现入口逐项去重，不导入集中持有/永久持有/固定安全边际成为新政策。[R15、R16] |
| AQR Buffett’s Alpha | ADOPT为独立解释/反证材料，不是第四个移植项目 | 研究质量/价值/安全暴露及融资杠杆的替代解释；不移植保险浮存金融资或海外收益。[R17] |
| Expectations Investing、Damodaran | ADOPT为原方法与独立算术校核 | 校核增长、再投资、回报、终值和企业/股权价值，不能据工作簿方便使用就声称任意代码/数据均为同一开源许可。[R08—R10] |
| FinanceBench | ADOPT问答—证据—复算的样例设计，REJECT引入全套裁判/数据服务 | 公开150例和总规模区分，许可及美国财报范围有边界；不直接外推旧模型测评到当前宿主。[R18] |
| 投资社区维护性capex讨论 | ADOPT为找反例的线索，不作为事实裁决 | 折旧与维护投入的不同假设回到原信/发行人披露核对，同一原作复述不是多源共识。[R19] |

## 3. Agent工程：逐项与现系统对照

| 方向/主要来源 | 当前事实和具体差异 | 取舍及最小接点 |
|---|---|---|
| 规划与并发：LLMCompiler、Google scaling、Anthropic multi-agent [R20—R22] | 原DAG和独立多空已存在；并发应围绕独立研究问题和工具依赖，顺序/共享证据任务不因多角色自然更快 | ADOPT依赖明确后并发、共享获取但判断独立；REJECT额外多Agent投票框架，不把论文百分比当本机收益 |
| Context/Skills：Anthropic context/tool use、AgentSkills [R23—R25] | 原Skill路由和知识release/top-k已经渐进披露；未显式给run/query的默认自动方法查询为固定通用句，适用/反证条件仅在选后进入内容 | WP-114 ADOPT问题导向有界对照；REJECT全量方法/工具schema注入和新增向量记忆 |
| 证据中段定位：Lost in the Middle [R26] | role_context.py已有首尾/offset窗口和冻结引用，尚缺一份已绑定证据内的literal定位 | WP-114 ADOPT单文本线性定位及完整上下文；论文只说明其所测模型的位置问题，不预断当前Astra一定同样失败 |
| 长任务和用户纠正：Claude Code issue [R27] | 社区有压缩后最新指令丢失报告，本项目有原请求/checkpoint、禁止把变更伪装成同请求重试 | ADOPT最新明确约束/范围的反例；保留旧hash，用户更正走关联新输入。该issue关闭为duplicate，不代表本宿主复现或已修 |
| 工具执行/恢复：LangGraph persistence [R28] | 本项目已有持久化、operation generation、成功分支复用、请求预算；外部UNKNOWN有专门语义 | ADOPT相同输入幂等、仅恢复受影响分支；REJECT导入LangGraph运行栈/独立checkpointer或无界重试 |
| 可观测性：CRISP [R29] | observability.py已做父子区间扣除与并行重叠；嵌套span不充分证明哪个等待阻塞交付 | 在WP-104原排障中ADOPT基于真实依赖/join的归因，未绑定则UNKNOWN；REJECT新追踪服务和事后回填历史 |
| 自动研究：RD-Agent [R30] | 现shadow/prospective、方法去重和研究评价已覆盖闭环 | ADOPT问题—有界变更—原对照—决定保留/撤销；REJECT自动修改Skill、扩大RL或新因子训练工厂 |
| 评测：Anthropic evals/contamination [R31、R32] | 现impact runner、golden、ResearchEvaluationContext、独立Review存在；静态覆盖不等于真实回答 | WP-115/116 ADOPT实际结果和错误归因、冻结真值/盲组；REJECT逐步骤仿真唯一正确路径及全局LLM裁判门 |
| 部署与成本 | 单机SQLite/Parquet/ObjectStore/DuckDB、宿主工具和原worker/budget已有，不缺容器平台 | ADOPT原链计量、版本回退和WP-107回收；REJECT额外服务/队列/GPU。未知usage为null，不用字符/估算延迟冒充真实节省 |

### 3.1 已由代码确认的优先修补

1. knowledge/provider.py：候选有匹配但summary全部超过上下文预算，当前返回NO_MATCHING_ADMITTED_SKILL。已有candidate_count/selected_count，需原位区分原因；否则错误诊断可能诱发多余召回/早停。缓存命中latency_ms=0不能覆盖前面的注册/指纹开销。
2. runtime_inputs.py：默认自动查询是“基本面 行业 估值 风险 反证 持仓 退出”，top_k=8；run/query显式成对输入有效，不存在此处强行覆盖合法显式查询的已证bug。计划只改自动查询并有界比较。
3. provider.py：name/decision_question/core_principle为主要匹配文本，适用、失效和限制在选后展开。添加它们是需对照的质量候选，不是无条件更好；必须防重复加权、否定和跨行业同词。
4. role_context.py：保留permitted evidence/binding/hash/rights，增加literal定位只在一份已冻结文本内扫描，命中返回offset及上下文，不另建全文索引或让用户给任意文件路径。
5. 文档/测试：性能文档max_total_seeds=40与现配置/CLI/schema的80不符；工作包顺序/状态和计划长句分别有重复断言。WP-116只处理这一个漂移和两组重叠，不借机清理业务门。

## 4. 多模态与检索：先证明具体错误，再增加工具

ALCE区分引用支持与完整，RAGChecker把检索与生成错误拆开，ConvFinQA研究多轮财务数值依赖；可以借这些评测维度接原有证据与答案，不需要引入其生成服务。[R33—R35]

OmniDocBench提供文档版式分层；GriTS可区分表格结构与内容差错。table-transformer仓库现已归档，作为评测思想参考不等于推荐新的活跃依赖。ColPali是候选页图像检索，找到正确页并不证明读对财务主体/单位/列。[R36—R38]

本轮ADOPT真实目标页样例与逐事实核对：页/表/行列、单位、期间、主体、合并/母公司、修订、可见日期；分开原件未得、检索未命中、解析错列、口径不适用和推断越界。只对有相应真实材料的版式报告结果，没有银行/保险/扫描表样例就列未覆盖。先原生文本，确有问题再沿既有页级OCR；图像缺刻度和原数据时保留定性。

本轮REJECT默认Docling/MinerU、全库OCR、多向量索引、图数据库和常驻GPU。当前没有人工标注的关键财报失败页证明替代工具能恢复而原路径不能。遇到新的具体失败页，应明确成本/恢复字段和退出标准重新决策，不建“未来也许用”的适配层。Docling模型下载/预置与远端服务开关各有语义，也不能混同。[R39]

## 5. 用户需求、自然表达与有限验收

完整需求及归属见开发计划场景表；重点覆盖研究新公司、持仓复核、利润/现金和同业、政策/宏观、价格条件、D1波段与中长线、明确分批、新增资金、重大事件、原论点复评、数字冲突、恢复研究和季度复盘。已有账户/风险预算功能未激活前，回答不能宣称具备。

现公开事实绑定、润色前冻结和漂移回退已能防部分表达改坏数字，但不能自动证明底稿原句挂对了来源或跨来源推断成立。WP-115应回查用户实际看到的一句话，检验原文是否支持，反向检查原文重要限定是否被省略；不再新建claim schema。

### 5.1 连续对话的正确状态语义

- 同输入中断：保持同请求，复用已登记工件，恢复真正未完成步骤。
- 用户更正本金/主体/期间/期限：通过现有入口关联新输入版本/新请求；旧冻结输入、旧收据和旧hash不改。按依赖复用仍适用的证据，而不是往原快照改字段。
- 改主体须重新核身份、财务和估值；只能共享仍适用的宏观/行业。改本金触及费用/数量及有关风险约束，改期间重新选披露和复算。若改为历史时点投资判断，不能用后来更正倒灌PIT。
- 已明确的信息不反复询问；两个解释都可能且会改变结果时，用一句话对齐。简单解释/查数不必全量研究，正式买卖/仓位结论仍走适用完整链。

### 5.2 表达示例与原则

HAX人机交互研究支持可纠正、合理展示能力范围等设计，但本项目是否更好理解仍要实际审读。[R40] 以下为措辞演示，非真实公司建议，方括号不是已取得引文：

> 我倾向先持有，等下一次披露再决定是否加仓。公司已签署合同，公告说明将分两年履行［合同公告，履约条款］。公告没有披露项目毛利率，所以暂时维持原来的盈利估计。下一份季报看两件事：相关收入有没有确认，现金有没有收回来。如果应收持续快于收入增长，加仓理由会变弱。

> 新闻说的是合同含税总额，年报列的是报告期已经确认的不含税收入［各自原文］。两者不能直接相减得到剩余订单，还需要确认这份合同已经履约的金额。

实质投资判断要求结论、期限和经营依据清楚；查数先答数字/期间/单位/来源，术语先解释，不强加投资建议模板。改进目标是判断明确、解释自然、条件具体、可回原文。去掉无信息的免责声明和内部状态倾倒，不删除会影响行动的不确定性；没有可靠量化就不用假概率或中性0分。专业概念在首次使用时用普通话说明，深度留在展开部分，不强制固定段数和理由数量。

### 5.3 有界评测与成本

首批按现矩阵选六类问题，冻结正例及会影响结论的近似负例；真实答案中至少核一个财务事实和一个跨来源推断；再验一次只改本金、主体、期间的跟进及同输入中断对照。扩面以真实失败和业务需求为依据，不默认重跑68场景。

先独立标注可接受结果与不得声称事项，关键数字和引文由第二审阅者复核。若有原版与候选版，在同冻结输入/模型/预算下隐藏版本做配对审读；只有一份答案则不能声称偏好改善。六组必核实际答案、必要正负例及纠正/中断已核且无候选修复，可按这些验证结项并把偏好改善标未测；缺必核用例不能记整包PASS。标注真值和盲组不混入给模型的上下文，避免公开基准答案污染。

| 维度 | 分母和记录方式 |
|---|---|
| 目标页找到 | 仅在已取得原件且确有目标页的问题中计算；另列原件未得数 |
| 数字与口径正确 | 数值、符号、单位、主体、期间、合并范围和版本同时核对；解析内容与最终答案分别记 |
| 引用支持/完整 | 有引用的原子事实中原文支持多少；需引用的原子事实中覆盖多少 |
| 推断/纠正 | 无依据断言、漏限定、错接修订、错误主体残留、未决冲突被抹平、局部重算及重复获取 |
| 用户理解 | 实际读者能否复述判断、主要不确定、改变判断的条件；保存造成误解的原句及原因 |
| 资源 | 真正外部发送/重试、模型调用/可取得token、工具展开/字节、墙钟、OCR页、峰值RAM、新增落盘和恢复重做；未知不填0 |
| 投资效果 | 只进原shadow/prospective/DSR/PBO路径，区分研究/执行/资金流；本轮不宣称alpha |

固定严重反例不得误采信，风格偏好不成为发布否决门。小样本报告例数，不外推稳定p95或显著提升。用一次证据满足适用Review和验收，验证扩展仅为尚未解决的具体风险。每项有界实验得到保留/撤销结论，不用未来自然样本让软件工作包永久挂起。

## 6. 原门控、成本与开发顺序

保留证据身份/完整性、PIT、重大财务冲突、资金恒等式、账本副作用、独立研究/委员会及正式发布的责任边界。公开信息缺失、未来不确定、预算不容纳、单源故障、OCR/H1未得、文风问题各按原路径恢复或限制依赖结论，不能一概升级为全局停止。不存在用“更灵活”抹去尚未满足的硬事实约束，也不存在新增统一置信度分数控制所有分支。

现Gate 0与当前WP关闭义务不变。WP-116为独立文档合同维护；WP-112—115准备工作可并行，正式接入依赖104/105；不额外等待109—111全完成。共改一个文件需串行集成，已有独立多空不为省资源合并。按现来源单次获取/多消费者、缓存版本、请求预算和worker运行，不新增队列、数据库、框架、模型训练或常驻裁判。

已测瓶颈优先，算法仅对有界集合工作：身份去重用既有发行人键；literal定位单文档线性扫描；知识排序不扩大候选，先测再优化；条件反演限制有限域/分段/迭代并披露不完备。不承诺尚未测得的加速百分比/资源下降。完成后稳定设计回现役文档，计划和YAML移除完成包，本研究记录仅保留真实来源/取舍需要的引用。

## 7. 来源与本地接点

以下为本轮核查的主要一手来源和少量明确标识的社区线索，核查日2026-12-05。上游自报性能、示例结果、流行度不等于本项目资格。固定源码通过官方GitHub接口读取；网页无法展示某固定blob时使用同仓官方文件接口，未绕过访问控制或执行上游代码。

| 编号 | 来源 | 本轮用途/界限 |
|---|---|---|
| R01 | [finterm项目](https://github.com/finterm-ai/investment-skills)、[固定版SKILL](https://github.com/finterm-ai/investment-skills/blob/7235d3411601036cc79137fa0aec0d587f2c8e19/skills/buffett-investment-framework/SKILL.md) | 方法卡结构，不采用硬模板或自报token宣传 |
| R02 | [固定版来源索引](https://github.com/finterm-ai/investment-skills/blob/7235d3411601036cc79137fa0aec0d587f2c8e19/skills/buffett-investment-framework/references/00-source-key.md) | 回原作与同源去重 |
| R03 | [FinRobot](https://github.com/AI4Finance-Foundation/FinRobot)、[V2说明](https://github.com/AI4Finance-Foundation/FinRobot/blob/6950e9a712ec76f382b7bc34c017077a742b6fad/finrobot_desktop/README.md) | 当前代际及确定性计算/叙事边界 |
| R04 | [peer_screen.py](https://github.com/AI4Finance-Foundation/FinRobot/blob/6950e9a712ec76f382b7bc34c017077a742b6fad/finrobot_desktop/finrobot/engine/compute/operators/peer_screen.py) | 成员/倍数资格分离及负P/E反例 |
| R05 | [FinRobot技能归属](https://github.com/AI4Finance-Foundation/FinRobot/blob/6950e9a712ec76f382b7bc34c017077a742b6fad/finrobot_desktop/skills/ATTRIBUTION.md)、[所指上游](https://github.com/anthropics/financial-services-plugins) | 转换归属与许可需逐文件核实 |
| R06 | [implied-expectations](https://github.com/Keenan-ux/implied-expectations)、[前向公式](https://github.com/Keenan-ux/implied-expectations/blob/b6d5fce17ab7683357059597b154a3a592d53137/src/implied_expectations/model.py)、[求解器](https://github.com/Keenan-ux/implied-expectations/blob/b6d5fce17ab7683357059597b154a3a592d53137/src/implied_expectations/solver.py) | 条件反演与独立非单调反例 |
| R07 | [前向测试](https://github.com/Keenan-ux/implied-expectations/blob/b6d5fce17ab7683357059597b154a3a592d53137/tests/test_model.py)、[反演测试](https://github.com/Keenan-ux/implied-expectations/blob/b6d5fce17ab7683357059597b154a3a592d53137/tests/test_solver.py) | 手算/往返设计；已读未执行 |
| R08 | [Expectations Investing作者教程](https://www.expectationsinvesting.com/tutorials) | 股价隐含预期的原方法 |
| R09 | [Damodaran工作簿](https://pages.stern.nyu.edu/adamodar/New_Home_Page/spreadsh.htm)、[增长与再投资](https://pages.stern.nyu.edu/~adamodar/New_Home_Page/invfables/growthdeterminants.htm) | 独立代数/行业适用性校核 |
| R10 | [Berkshire 1986年原信](https://www.berkshirehathaway.com/letters/1986.html) | 所有者收益、维护投入及估计属性 |
| R11 | [Porter原访谈](https://www.hbs.edu/ris/Publication%20Files/Value-Investor-Insight-12-13-Michael-Porter-interview_c606ce75-e56f-4ca1-9a20-13a1e8f29c20.pdf) | 竞争力量和价值分配，非行业机械评分 |
| R12 | [FinLoRA Buffett教程](https://github.com/Open-Finance-Lab/FinLoRA/blob/main/docs/source/tutorials/buffett_agent.rst) | 参数微调与方法可靠性区分 |
| R13 | [ai-hedge-fund](https://github.com/virattt/ai-hedge-fund) | 教育性项目/重复运行栈 |
| R14 | [TradingAgents当前主分支](https://github.com/TauricResearch/TradingAgents) | 当前TypeScript模式，区别旧博客 |
| R15 | [CapexGraph](https://github.com/Mrjie7205/CapexGraph) | 行业链与现役Serenity/监控去重 |
| R16 | [段永平技能示例](https://github.com/kangarooking/duan-yongping-skill) | 社区方法线索，不作新策略权威 |
| R17 | [AQR Buffett’s Alpha](https://www.aqr.com/Insights/Research/Journal-Article/Buffetts-Alpha) | 暴露与融资的替代解释 |
| R18 | [FinanceBench原发布](https://www.patronus.ai/research/financebench) | 财报问题/原文证据/人工复核及许可范围 |
| R19 | [投资者社区讨论](https://thecobf.com/forum/topic/17969-brk-valuation/page/4/) | 社区分歧只用于反例发现 |
| R20 | [LLMCompiler](https://arxiv.org/abs/2312.04511) | 依赖工具调用并行，非本机速度证明 |
| R21 | [Google Agent scaling研究](https://research.google/blog/towards-a-science-of-scaling-agent-systems-when-and-why-agent-systems-work/) | 任务结构/协作成本，2026-01-28 |
| R22 | [Anthropic多Agent研究系统](https://www.anthropic.com/research/multi-agent-research-system) | 独立研究拆分和协作成本 |
| R23 | [Anthropic context engineering](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents) | 有界上下文、按需取证 |
| R24 | [Anthropic advanced tool use](https://www.anthropic.com/engineering/advanced-tool-use) | 工具发现/编排模式，非供应商迁移 |
| R25 | [Agent Skills规范](https://agentskills.io/specification) | 渐进披露，现系统已覆盖主要结构 |
| R26 | [Lost in the Middle](https://arxiv.org/abs/2307.03172) | 位置敏感的实验设计线索 |
| R27 | [Claude Code issue 23776](https://github.com/anthropics/claude-code/issues/23776) | 社区压缩丢指令报告；非本宿主复现 |
| R28 | [LangGraph persistence](https://docs.langchain.com/oss/python/langgraph/persistence) | 持久化/恢复合同对照，拒绝重复运行栈 |
| R29 | [CRISP, USENIX ATC 2022](https://www.usenix.org/conference/atc22/presentation/zhang-zhizhou) | 因果依赖的关键路径诊断思想 |
| R30 | [Microsoft RD-Agent](https://github.com/microsoft/RD-Agent) | 有界研究迭代，拒绝重复训练工厂 |
| R31 | [Anthropic Agent evals](https://www.anthropic.com/research/demystifying-evals-for-ai-agents) | 结果与轨迹、实际失败分类 |
| R32 | [Anthropic eval awareness](https://www.anthropic.com/research/eval-awareness-browsecomp) | 公开答案污染与独立真值 |
| R33 | [ALCE, EMNLP 2023](https://aclanthology.org/2023.emnlp-main.398/) | 引用支持与完整 |
| R34 | [Amazon RAGChecker](https://github.com/amazon-science/RAGChecker) | 检索与生成分别归因 |
| R35 | [ConvFinQA, EMNLP 2022](https://aclanthology.org/2022.emnlp-main.421/) | 多轮财务计算依赖 |
| R36 | [OmniDocBench](https://github.com/opendatalab/OmniDocBench) | 真实版式分层与解析诊断 |
| R37 | [Table Transformer/GriTS](https://github.com/microsoft/table-transformer) | 表结构/内容拆分；仓库现归档 |
| R38 | [ColPali](https://arxiv.org/abs/2407.01449) | 视觉页检索不等于财务认证 |
| R39 | [Docling高级选项](https://docling-project.github.io/docling/usage/advanced_options/) | 模型资源与远端开关，各自有成本边界 |
| R40 | [Microsoft Human-AI Interaction Guidelines](https://www.microsoft.com/en-us/research/publication/guidelines-for-human-ai-interaction/) | 可纠正/易理解设计；须本地真实审读 |

本地最小接点：src/astock/knowledge/provider.py、research/runtime_inputs.py、research/role_context.py、research/diagnostics.py、research/price_pressure.py、research/observability.py、schemas/knowledge_completion.py、schemas/full_research.py、schemas/serenity_v2.py、investor_orchestration/answer_projection.py与gateway.py；现有方法吸收/发布、业务矩阵、ResearchEvaluationContext和质量runner。完整开发动作、唯一owner、依赖、正反例、预算与退出见唯一开发计划，本文不维护第二份任务状态。
