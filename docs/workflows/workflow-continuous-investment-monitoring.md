# Workflow：持续投研、入场跟踪、持仓复核与模拟订单恢复

## When to use

把一次性的公司研究/荐股结果转化为可恢复的生命周期管理：持续观察行情、公告、新闻线索、Catalyst/KPI、复核期限和开放模拟订单，在变化真正影响投资判断时只重跑受影响研究模块，并把入场、持有、加减仓和退出条件保持为可审计状态。

## 前置边界

- 本系统没有真实券商接口；既成真实交易由用户确认后记录到账户事件。
- Continuous Monitor 只执行确定性采集、事件判断、typed rule 和已确认模拟订单回放；不会从自然语言猜交易阈值。
- 新闻/社媒只作线索。公司关键事实必须回到交易所、CNINFO、监管机构、发行人公告/财报等更强来源。
- 语义研究任务必须由可用 Research Agent 消费。若机器当前没有独立 Agent worker，任务持久排队，不能冒充已分析。
- 外部源 health 与 circuit breaker 必须按 `(provider, capability)` 隔离；5m/60m 原始行情同步也不得回写或污染 provider-wide probe health。
- Search/Web 只能在 `SourcePolicyGate` 允许的能力边界内使用：普通 Search 不能证明 Universe、连续 OHLCV 或公告 negative proof；交易所/官方站点 exact-item PDF 只能证明该具体文档，不能冒充 CNINFO 全分页枚举。

## Flow

1. **会话恢复**：恢复 external account + paper account → 读取 `continuous-monitor-status` → 优先处理当前持仓/目标标的的 material 未解决事件与 pending task → 以通过审计的 preflight 快照 best-effort 更新 Git-ignore 的 `user_state/position_tracking/`。文档投影失败不改变 canonical 持仓，也不能触发 NEEDS_INFO。
2. **新单股研究**：`$company-deep-research` 完成正式链 → `$continuous-investment-monitor` 以 `ANALYZED` enroll → 仅把已有结构化证据支持的价格/回撤/复核条件写成 typed rule。正式 WAIT/WATCH 且进入时机不成熟的高潜力标的继续留在观察集合，而不是要求用户再次发问才跟踪。
3. **荐股**：`$candidate-scan` 完成 seed → promotion → candidate → 单股深研/投委会；只有正式 WATCH / APPROVE_SIMULATION 集合以 `RECOMMENDED` enroll。
4. **常驻循环**：60m canonical 行情、CNINFO、GDELT lead、Catalyst、scheduled review、paper replay 按各自 cadence 执行；每 target/source 独立 cursor、backoff 和失败隔离。
5. **事件分流**：
   - 普通价格更新：只更新观察状态；
   - typed entry/drawdown/exit：创建最小研究复核任务；
   - 财报/业绩/重大公告：Evidence / Financial Integrity / Fundamental / BaseCase / Committee 按 affected modules 重跑；
   - 新闻 lead：先 `$evidence-investigation`，验证后才允许进入事实层；
   - Catalyst 到期/变化：只重跑 Catalyst 声明的 affected modules；
   - 开放 paper order：只对既有已确认订单运行 deterministic replay，fill 后再形成持仓变化事件。
6. **研究闭环**：Research Agent 消费 pending task → 复核证据和受影响模块 → 更新正式冻结研究/交易计划 → `continuous-monitor-reviewed` → ack 已处理事件。
7. **组合闭环**：持仓发生 fill、material thesis delta 或风险阈值变化时，调用 `$holding-monitor` / `$portfolio-manager`；组合层不能覆盖单股 REJECT/WATCH/NEEDS_INFO。
8. **按需跟踪**：外部调度或手动触发复用 consented binding 与稳定 bucket；默认盘前 08:40、盘后 15:30 为配置参考。宿主按开闭市、距上次核验和已知事件选择本轮来源，覆盖区间从本持仓轮次或上次核验开始。闭市可只查新闻、产业/竞品、公告治理和政策。默认D1满足波段/中长线判断，60m仅显式按需且预算内补充；小时失败不影响日线或独立研究，只提供紧凑量价/波动摘要。原始新闻仍是线索。对照建仓时冻结的条件，按实质变化写回对应维度并由现有 outbox 去重。
9. **可选平台复核**：若 ChatGPT Scheduled Tasks 在当前账户/连接权限下可用，创建少量盘前、盘中、收盘后复核任务。每次运行都重新读取 canonical 持仓和正式观察集合，按 `max_subjects_per_run` 分批；只在 material change 时通知。任务创建/启用不能冒充某轮已经成功读取本机项目，实际运行证据单独核验。平台任务不得提交真实订单、创建模拟订单或执行 paper replay。

## Stop conditions

- 单一 provider 故障：该 target/source 有界退避，其余来源和标的继续。
- 公开政策端点失败：转宿主Web核官方原件，接回同一任务；已得单篇可定性研究但不冒充全族枚举，未知未来效果保留条件。只有私人依赖才询问用户。
- 60m 无法确定小时内成交路径：升级到 5m fallback；5m provider 按 `market.raw_5m` capability 独立熔断/切换。若只剩单一来源，结果保持 `SINGLE_SOURCE_5M` 降级语义；存在既有 canonical 且本轮任一 provider 失败时不得覆盖既有 canonical。仍不确定则不伪造 fill。
- Agent worker 不可用：持续采集/规则/paper replay 继续，语义研究任务保持 PENDING，下一次 Agent 会话优先消费。
- daemon lease stale：新实例允许接管；未 stale 时第二 owner 必须拒绝。

## 验收

- 同一事件不会重复入库或重复生成研究任务。
- 单 source 失败不会阻塞同 cycle 其他 source/target。
- “某标的怎么样”正式研究后成为 ANALYZED watch target；后续即使未持仓仍跟踪 entry/catalyst/thesis invalidation。
- “请进行荐股”只把完成正式深研的推荐集合纳入 RECOMMENDED；seed/candidate 不直接买入。
- 已确认开放模拟订单会在 daemon 中持续回放；daemon 从不自行创造订单或绕过账本形成持仓。
- material event 只触发必要模块，不做无差别全文重研。
- 正常投资者回答不暴露内部运行术语。
- 按现行影响计划验证改动涉及的采集、幂等、续接和账本合同；只在共享基础或未解释跨域风险扩大时扩展到全仓。不得重复运行已足够证明本次改动的检查。

## Antigravity 的可选原生事件

官方 [Hooks 协议](https://antigravity.google/docs/hooks) 的 workspace 配置使用 `.agents/hooks.json`。用本项目 Python 执行 `python -B -m astock.investor_orchestration.antigravity_hooks install --root <项目绝对路径>`；安装器写入实际绝对 Python/项目路径，合并保留已有 hooks，单次观察限制为 10 秒。迁移项目目录后重新执行安装。它只适用于 Antigravity，其他宿主照常使用既有业务命令。

SessionStart 只在已有 canonical StateStore 记录宿主提供的 conversationId 和本项目 workspace，并按官方 injectSteps 协议向当前会话注入这两个已验证的绑定元数据；不读取 transcript、lastUserInput 或 error 正文。使用该注入的真实会话 ID，在现役 `watch_campaign begin` 已返回 owner/round/lease 之后执行 `python -B -m astock.investor_orchestration.antigravity_hooks bind --root <项目绝对路径> --conversation-id <宿主真实ID> --campaign <campaign_id> --slot <am或pm> --owner <原owner> --round-id <原round_id> --lease-generation <原generation>`。不得猜“最近会话”，也不得把 PreInvocation.invocationNum 当成 Stop.executionNum。

Stop 仅在已绑定、未过期且同代际的 campaign 上调用既有 HostContinuationPolicy/checkpoint。`max_steps_exceeded` 或 `error` 且 `fullyIdle=true` 时保存原进度为 PARTIAL，供下一次业务执行续接；不增加完成数、不重置请求预算。普通 model_stop、未知原因和仍有后台任务的停止只作观察。Stop 与失败的 hook 输出 `{}`；SessionStart 仅注入绑定元数据，不强制继续、不加定时器。

一个会话的观察绑定保持不可变。新 round、未知会话、错 workspace 或迟到旧 lease 只能使该 native 观察不适用，业务继续沿原 coordinator/checkpoint 执行，不要求用户为此另开会话。协议 fixture 与配置安装可在本地验证；只有目标宿主真正触发后才登记原生运行成功，安装配置本身不算触发证据。
