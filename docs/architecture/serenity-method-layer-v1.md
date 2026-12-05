# Serenity 方法层架构 v1

> 状态：CURRENT
> 是否已经实现：是
> 更新日期：2026-12-05
> 活动注册表：`configs/research_skills.yaml` / `research-skills-v4`

## 1. 定位

Serenity 是 AStockMultiAgent 的证据约束型 Specialist 方法层，不是独立交易系统、第二套估值系统或额外投委会。项目不 vendoring、也不在正常运行时执行两个上游仓库源码；只把冻结并审计过的方法映射成本地 typed contracts，再由现有 Research Runtime、Evidence/PIT、Committee 与 Portfolio 链消费。

当前上游为 `muxuuu/serenity-skill` 与 `haskaomni/serenity-skill`。活动上游审计由 `configs/research_skills.yaml` 指定，二者共享 `third_party/audits/serenity/local-adaptation-release-v2.json` 证明本地适配文件身份。上游审计冻结不随本地改动重写；已审查的本地实现变化在共享 release 中同步文件和集合哈希，历史 manifest 仅供来源追溯。

## 2. 当前机器合同

- `configs/research_skills.yaml`：活动 Skill registry、`source_family`、`selection_group`、资源预算与 family limit。
- `src/astock/schemas/serenity_v2.py`：历史兼容的 typed method contracts；新代码不再继续向该单体文件堆叠。
- `src/astock/schemas/serenity/`：Serenity 新领域 facade 与 compiler schema。
- `src/astock/research/serenity/`：确定性输入编译、Evidence/PIT policy 与 CLI。
- `src/astock/research/runtime.py` / `runtime_inputs.py`：多 Serenity Delta frozen recovery 与旧单值兼容。
- `src/astock/research/open_source_audit.py`：上游 audit 与共享 Local Adaptation Release 防漂移验证。

## 3. 多方法协同

同一 BaseCase 可以在既有 Specialist 资源预算内选择多个互补 Serenity Delta。路由同时执行三层约束：已有 `incompatible_skills`、`selection_group` 去重，以及 `source_family_limits`。当前 `SERENITY` family 上限为 2，避免增长、估值、趋势等相关方法机械堆叠；显式请求违反这些约束时 fail closed。

历史 `serenity_delta_artifact_id` 单值 frozen input 继续兼容；新的 canonical 字段为 `serenity_delta_artifact_ids`。多个 Serenity Delta 可以共同进入 Research Memo，但不新增 Committee 投票权，也不改变交易分类或 Portfolio 权限。

## 4. 确定性输入编译

`SerenityInputCompiler` 只自动生成能够从既有 canonical facts 机械复算的字段：

- 20/50/100/200 日均线由同一 canonical D1 数据集直接计算，绑定 market/symbol/adjustment mode、quality report、content hash、as-of 与 frozen evidence；少于 200 根、质量失败、未来数据、hash/identity 漂移或 PIT 不合格均拒绝生成。
- `FundamentalModelBundle` / `ValuationPack` 只建立 artifact/hash binding，不复制 Forecast/Valuation 数值，不形成 Serenity 自己的平行估值账本。

产业必要性、事件因果、增长假设、反证、迁移信号等语义研究仍必须由研究链显式形成并绑定证据，compiler 不推断或补写这些事实。

## 5. 开源治理

活动 upstream manifest 负责冻结 repository、commit、MIT license、reviewed files、local mappings 与 adaptation decision；共享 `LocalAdaptationRelease` 单独冻结当前本地实现文件 hash。这样一次本地安全重构只需更新一个共享 release，而不会在两个 upstream manifest 中重复维护同一套本地 hash。

`open-source-audit-status` 是当前离线审计入口。正常 runtime 保持 `normal_runtime_network_required=false`、`source_vendored=false`；上游 commit 变化只能触发开发审计/升级决策，不能自动下载、替换 contract、改变权重或取得生产权限。

## 6. 永久边界

Serenity/scorecard/Juglar 输出只能是 evidence-bound Delta 或 report-only metric，不能直接产生目标价、仓位、交易权重或订单。所有 method-node evidence 继续受 frozen Evidence Pack、Evidence Grade、PIT、validity window 和 conflict gate 约束。

Forecast/Valuation 的唯一数值账本仍是 Phase 9 Python deterministic artifacts；Committee、Portfolio、TradingClassification 与 paper confirmation 不因 Serenity 改变，Serenity 也不会引入真实券商执行能力。任何 compiler、审计或多 Delta 恢复失败都只能降级到显式研究/NEEDS_INFO，不能放松这些硬门。

## 7. 性能与回滚

路由集合规模很小，family/group 冲突检查为小常数 O(n²)，不值得引入额外图基础设施。日均线 compiler 单证券扫描 O(n)，只读取已有 canonical bars，不复制全市场事实；正常路径不增加上游网络 I/O。

回滚时可关闭 compiler/autoresolve 并继续接受旧单 Serenity frozen input；回滚对应的活动审计必须与恢复的本地实现一致。回滚不得删除历史 artifact、原始 Evidence 或 ObjectStore 内容。

## 8. 验收入口

核心回归覆盖 `tests/unit/test_open_source_audits.py`、`tests/integration/test_research_core.py`、`tests/integration/test_research_diagnostics.py`、`tests/integration/test_research_runtime_complete.py`。验收服从 `AGENTS.md` 的影响分级：在冻结输入上完成实际受影响专业测试、Ruff、Pyright、文档合同、差异卫生与独立缺陷审查；只有共享基础、迁移/依赖或未解释跨域影响等条件才扩大至全仓测试。

## 9. 投资方法选型与本地消费（2026-12-05）

本轮主源、固定版本、许可边界和独立反例归档在 [投资与 Agent 研究记录](../scouting/2026-12-05-investment-agent-research-plan.md)。选择 `investment-skills` 的方法提问、FinRobot 的可复算财务/同行分工，以及 `implied-expectations` 的价格条件问题。适配沿当前方法、行业、估值与诊断入口完成，不复制其 Agent 栈或把人格相似性当作研究质量。

### 方法增量先核实际 release

`planning/reviews/investment_methods_20261205.json` 绑定实际 ACTIVE release、检索到的现有方法和原始文献。所有者收益、营运资本、维护投入与区间反证已被现有方法覆盖，本轮裁决复用，新增发布为零。维护性资本开支未拆分时保持有依据的区间或定性；CFO 已含营运资本变化时不得重复扣减，也不令维护投入机械等于折旧、全部资本开支或固定 min 函数。1186 是该次实际 release 的清点值，不是运行时要求凑齐的方法数量。

### 竞争身份与估值可比性分别判断

`research/enterprise_intelligence.py` 及原行业合同按发行人归并经营身份。确实竞争但亏损的公司保留为竞争者，其不适用的 P/E 不进入倍数中位数；同一发行人的 A/H 等上市证券不重复增加产业样本。每个发行人在一次可比倍数计算中只使用预先选定的一个证券口径，避免输入顺序决定结果。

新增认证 P/S 从已登记、同年度、同发行人、合并口径的 CNY 收入出发。报价与有效普通股股本必须匹配证券、股类、单位和时点；有效股本可来自独立公告，经 ClaimEvidenceBundle 与冻结 EvidenceSufficiency 证明，不要求机械地出现在同一份年报。缺少这一证明只降级对应倍数，旧供应商历史倍数仍保留其原标签，不能伪装成本轮认证值。政策研究继续区分政策发布、获单、收入确认和现金到账，未兑现传导不自动进入盈利事实。

### 股价隐含条件的受限反演

`research/price_pressure.py` 复用原 ValuationPack、DriverTree 和正式价格来源；只对有界、单驱动、已证明非平坦仿射的 FCFF 前向图证明唯一解，并以同一前向模型往返核对。非线性有限采样、多解、平坦、无解或证明不足保留对应解释，不任选一根或填零进入标量诊断。预测与折现、税率、股本及企业至股权价值桥仍由原合同约束。

向 `market_implied_growth_rate` 提供新增认证值的正向语义桥目前限年度收入同比：核已登记上一年度收入，以及同主体、期间、单位下 `R_previous * (1 + growth)` 的图端点。净利润、EPS 与稀释 EPS 没有同等已实现的正向认证桥，不能因数值看起来相近而混用。条件反演用于解释“在这些假设下价格要求企业做到什么”，不自动改目标价、账户或风险预算。未采用上游通用端点求根器和固定美股税率/折现默认值。

上述机制和归档来源对照验证本地计算与证据口径；实际投资收益、用户偏好和宿主 token/费用改善须另有对应观测，不能从软件测试推导。
