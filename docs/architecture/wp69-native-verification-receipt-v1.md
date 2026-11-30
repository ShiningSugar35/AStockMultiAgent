# WP-69 原生宿主观测与启用边界

> 状态：CURRENT；更新：2026-11-29（Asia/Shanghai）
> 范围：可选 Antigravity Hook；普通投研、监控和独立多空流程不依赖本实验

## 已有真实证据

2026-11-22 的原生执行 Agent 在会话 `fd24f731-5a52-4fff-a19d-bc83465d1e5e` 记录了 SessionStart 注入的会话身份与 `D:\\AStockMultiAgent` 工作区，以及实际 Search 返回。原始报告和完整历史保存在提交 `f78a230`；其 durable run 为 `lr_mwqg3vki_c31a06219b1b`。

GPT 独立审查核实同名 SQLite checkpoint 存在，并接受原执行 Agent 保存的原生启动记录和注入证据。当前行之后已更新，不能仅凭最新单行时间戳重新证明第一次启动早于首轮输入。工作区规则与20项 Skill 的发现记录也仅在当次观测范围内成立；目录枚举、文件字节或静态配置不证明宿主实际注入了全部 Skill，更不等于 token 计量。

| 验证对象 | 当前结论 | 证据边界 |
|---|---|---|
| 原生 SessionStart 与工作区身份 | 已有正向证据 | 来自原生执行报告，独立确认现有 checkpoint |
| 真实 Search | 当次可用 | 原生工具实际返回；不能外推另一宿主 |
| Stop 错工作区、非空闲、无绑定、重复/迟到事件 | 软件与录制反例通过 | 不是有效业务轮次上的原生中断 |
| 有效绑定后的原生 Stop→重连→同请求续跑 | NOT_OBSERVED | 尚无真实往返事件与保留预算的轨迹 |
| 独立 Fetch 原语 | NOT_OBSERVED | 未观察到单独工具；现有 HTTP 原件链继续可用 |
| 实际装载 token/context、配对成本质量 | UNKNOWN | 无面板/可靠计量，不用文件字节估算 |

独立录制验证曾通过22项，回执 `20261122T094254Z-4e29f53b`；该历史结果不冒称本轮稳定树测试。原始15项 Hook 回执为 `20261122T091907Z-9a319dfd`。

## 2026-11-29 实际复查

- 现役 status 回执 `20261129T060646Z-f047fa6f` 显示会话 `binding=null`，最后 Stop 为 `execution_num=1 / reason=UNKNOWN / fully_idle=true / ROUND_NOT_BOUND`，仅表示登记状态。
- 环境检查回执 `20261129T060807Z-2b2f1b75` 当时未发现 PATH 中的 `agy` / `antigravity`，相应进程计数为0。本轮再次调用 Windows backend status 得到 `unavailable / fetch failed`；这表示控制桥不可达，不能据此虚构新的宿主、绑定或中断事件。
- 已修复同凭据 bind 重试在租约释放、接管或过期后仍返回 BOUND 的状态误报；现核实 owner、代次、到期与状态后返回 STALE_LEASE。Stop 写入原本已有租约校验，未观察到这次状态误报造成真实研究停顿。

## 2026-11-30 桌面桥复查

本轮 `windows_backend_status` 返回 `connected`、`windows-mcp 4.2.6`、`system_full`。`windows_list_tools` 返回 19 个原生工具，包含桌面 Snapshot、Process、Scrape 和输入操作，列表中没有 Antigravity SessionStart、Stop、业务轮次绑定或模型用量计量接口。此次观测更新的是 Windows 桌面桥可达性。原生会话身份沿用上方历史证据；本轮没有取得新的业务轮次、空闲中断、重连、独立 Fetch 或 token 计量记录。

## 恢复验证与启用决策

宿主可操作时，使用 SessionStart 注入的真实身份和现有业务轮次实际取得的 campaign/round/lease 绑定；先保留原请求、checkpoint和已用预算。等待宿主真实产生 fully-idle 中断，再重连核验恢复的请求与预算，检查后继接管代次和迟到旧回调。不得手工提交仿真事件冒称原生成功；命令与条件见[持续研究工作流](../workflows/workflow-continuous-investment-monitoring.md)。

节点折叠继续 **DO_NOT_ENABLE**。独立 Bull、Bear、Reviewer 保持分开；只有真实匹配输入、证据与预算的成对轨迹，以及独立质量审查，才能考虑切换。缺少这些观测属于可选能力的启用边界，不增加常规投研前置条件、不建立新数据库、调度器或付费模型接口。软件修复与外部宿主验收分别报告。
