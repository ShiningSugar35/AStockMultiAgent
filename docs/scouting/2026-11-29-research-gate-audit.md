# 研究门控与提前退出审计

2026-11-29，以 `bcb9781` 为比较基线。沿七个工作包的实际消费者区分研究证据、实验资格、组合实施和正式发布。下表的测试定位指仓库回归用例，本次运行结果由最近验收统一记录。

| 工作包与反例 | 触发条件、退出范围及可继续事项 | 实现及回归定位（相对仓根） |
| --- | --- | --- |
| WP-79，已有日线但缺公司行动父本 | 当期 Amihud 留空并记录 `ACTION_COVERAGE_UNAVAILABLE`，缺最后一对有效观察的共同性也留空。含该系列的增强实验中，所属家族合成值会留空；其他家族照算，已核验的原件、单系列审计和覆盖率随报告返回。核心历史策略不接该实验规格。保留本门，避免把除权、停牌或旧配对解释为新冲击。 | `src/astock/investor_orchestration/regime_liquidity.py:249–256, 291–311`；同目录 `regime_features.py:119–127, 253–290, 309–321`；`tests/unit/test_regime_liquidity.py:93–143` |
| WP-80，20日不齐或比较输入来自未来 | 原 Seed 先合并价值、行业、盲选并确定状态。仅显式给定流动性输入才附加比较。缺扫描回执、超过500家公司或16 MiB、源不合格返回比较缺口；单公司缺配对跳过该样本。不改原 Seed 席位，不把趋势条件强加给基本面。既有五个批次中，9月25日64个标的仅6个可配，K=10席位替换率不可评；仍可读取原Seed。 | `src/astock/candidates/seeds.py:1600–1648, 1671–1684, 1772–1833`；同目录 `seed_liquidity.py:117–157`；`tests/unit/test_seed_liquidity.py:77–113`；历史只读回执 `20261128T174716Z-2c1dfc8b` |
| WP-81，MILP超时且候选股数不合法 | 默认只用启发式。显式对照最多20只、每腿至多2种数量等差区间、最多140变量。即使 solver 返回候选，仍复核申报量、费用、现金及风险。夹具中的1801股不合法时返回原可行投影。两种方法均不可行或账户版本已变，只拒绝该实施投影，保留研究目标与原因。 | `src/astock/schemas/portfolio_decision.py:940`；`src/astock/portfolio/discrete.py:52–68, 141–164`；同目录 `implementation.py:263–296, 302–342`；`tests/unit/test_portfolio_implementation.py:154–170` |
| WP-82，证据分页与角色提交 | 分页是读取视图。单个证据缺失、摘录对象损坏或身份不合时保留该项状态，同行可用证据继续返回；用 `next_page`、原文偏移按需展开。提交仅可自动去掉一层外部 JSON 围栏，再走原模型校验。错误事实或来源越界退回对应提交；其他角色及已存证据继续有效。 | `src/astock/research/role_context.py` 的 `parse_role_submission`、`evidence_window`、`project_evidence`；同目录 `team_cli.py:27–47, 155–171`；`tests/unit/test_research_role_context.py:41–59, 210–222` |
| WP-82，争议复核旧文本回调误拒 | 基线把以方括号开头、首个任意代码围栏或正文提及 `"schema_version"` 的回复当成结构化报告。`[复核意见] 现金流证据不足。` 因此卡在已领取的 `RESERVED` 状态。受影响的是可选争议复核回调，并无整请求已中止的运行记录。本轮按显式 JSON 标识和数组形态识别，保留文本回复；错误 JSON 报告、引用未冻结来源仍拒绝。相同 operation/input 可以修正回调，不再领取一次模型生成；回复无发布权。 | 基线 `src/astock/research/role_context.py:55–63`；现役 `_structured_review` / `validate_review`；同目录 `team.py:1335–1343, 1376–1384, 1386–1426`；`tests/unit/test_research_role_context.py` 的 `test_rubric_conflict_unknown_na_and_late_callback`、`test_reviewer_accepts_prose_on_same_reservation_after_invalid_typed_callback` |
| WP-83，全市场政策先于选股发生 | 基线要求每份政策档案都填六位公司代码，导致真实的全市场政策在选股之前无法如实完成。宏观、政策、流动性与全市场采集原为并行分支；受政策节点影响的是后续行业比较。本轮允许市场级 `PolicyRegimeProfile.company_id` 为空，来源和措施仍绑定；宏观等并行分支可独立完成，其他依赖完成后政策结果使行业比较就绪。公司级计划仍要求档案与公司身份一致，`CASH_RECEIPT_OBSERVED` 仍要求明确发行人及原有凭证。 | `src/astock/schemas/research_team.py:86–96, 110–118`；`src/astock/research/team.py:727–739`；`tests/unit/test_policy_transmission.py` 的 `test_market_wide_policy_completes_without_a_fabricated_company` |
| WP-84，历史独立试验数未知 | 真实 FINAL_TRAIN 血缘合格时照常保存实验及留出结果。样本不足时 DSR/PBO 可分别留空；16期、2候选的现役用例中 DSR 为空而本次训练候选集的 CSCV-PBO 可算。工作量超过2000万则仅退回统计诊断。若登记的训练血缘、版本、日期或家族封存不一致，拒绝该实验的正式结果。保留校验，不凭已观察候选数推断历史独立N。 | `src/astock/experiments/market_evaluator.py:384–427, 436–452`；同目录 `selection_seal.py:564–592`；`tests/integration/test_strategy_validation_cli.py:126–140, 343–371` |
| WP-87，合法空、停牌与公告缺页 | 官方休市窗口可为空，已证实停牌不生成可交易报价。日线中间缺一天只认可此前连续覆盖，其他实际行和原始来源仍在回执内。公告验证全部页及终页且总数为零，返回 CHECKED/NO_EVENTS；只取得一部分时返回 INCOMPLETE，保留来源，不推进该公告水位。保留身份、时点和终页门。 | `src/astock/core/dataset_contracts.py:118–191`；`src/astock/market_data/reference.py:2423–2468`；`src/astock/investor_orchestration/scheduled_input_coverage.py:1008–1042`；`tests/unit/test_dataset_contracts.py:63–114` |
| WP-87，固定官方PMI地址仅返回上一期 | 下一期待发布，当前最近应有期仍可消费；新期已到而只有旧期，本系列的当前值为空。重抓旧页不会洗新经济期；原件仍可按历史期间读取。已核实的官方提前发布可以选入。公开补证应定位新一期官方原件并走现有采集和日期校验。本审计未执行一次真实新期采集。 | `src/astock/core/dataset_contracts.py:220–245`；`src/astock/investor_orchestration/macro.py:681–716`；`tests/unit/test_dataset_contracts.py:150–193`；[现役数据消费者](../architecture/source-consumers-v1.md) |

## 待验证的政策产物完整性缺口

另有一处既存完整性缺口需要单独处理：全市场政策任务的 `readiness_checks` 为空，`team.py:1912–1927` 虽计算成员类型及证据绑定是否完整，却可能向提交入口返回空检查集。此处已静态核对，尚未独立运行异类成员负例；本轮正常回归只证明合格市场档案可以完成，不能据此证明所有 `COMPLETE` 政策结果均可信。不能直接在全局配置新增 `POLICY_REGIME`：计划创建要求检查键与配置一致，而旧冻结计划仍读取当前必需键，粗暴新增可能使旧计划永久不就绪。WP-89优先在现有产物提交边界复用已算出的类型/证据完整性，覆盖新旧计划，保留合法未知、部分研究及公司既有显式降级；不改旧CAS、不把政策阶段或到账提升为统一推荐前提。

## 公共缺口、私人输入和发布

公司研究续接先识别已绑定的原件。即使达到时间、传输或自动轮次预算，仍允许以 `allow_network=False` 调用同一采集器并消费冻结材料。没有可消费原件且预算用完返回预算状态。只有现役公共路线有全部已查空的证明才可返回 `PUBLIC_DATA_UNAVAILABLE`；`NEEDS_USER_INPUT` 须有具名、未解决的私人材料或授权需要。关闭策略先计算私人依赖的后继，其余公开分支仍可自动进行。可定位 `src/astock/research/continuation.py:941–1028, 1173–1184, 1389–1425, 1439–1456` 及 `src/astock/investor_orchestration/closure.py:164–215`。

这些路径支持按依赖消费已得材料。可选流动性、实验评价或实施比较的资格不足，不足以要求用户提供私人资料。公司身份、原件完整性、同期间财务恒等式、合法交易数量和正式发布权限继续由原领域校验。此处的结论限于列出的消费者与反例，未估计线上误阻断发生率。WP-69 的宿主可见性与绑定状态另见[原生会话回执](../architecture/wp69-native-verification-receipt-v1.md)。
