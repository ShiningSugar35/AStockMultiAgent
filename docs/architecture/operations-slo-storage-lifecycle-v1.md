# Operations SLO 与存储生命周期架构 v1

> 状态：CURRENT｜更新日期：2026-12-05

## 目标

R-03 为现有运行时补充有界存储治理和业务 SLO 视图，不建立第二套对象存储、监控数据库或调度器。事实对象、SourceSnapshot、Evidence、报告 manifest、用户状态和账本继续由既有 StateStore/ObjectStore/Artifact Registry 管理。2026-09-24 起，生命周期同时治理测试/Agent 执行现场，解决 `.ai-bridge/quality-runs`、`runtime/longrun`、`runtime/worktrees` 等目录无界增长的问题。

## 开发工作区目录契约

`configs/workspace_layout_v1.yaml` 是唯一精确名称/类型策略；`scripts/workspace_layout.py` 只读枚举根及 `runtime` 一级元数据（每类4096条、含目录和点号、不以 Git tracked/ignored 状态筛选），不读取业务文件内容或跟随已发现的 symlink/junction/reparse。`run_local_quality.py` 在现有命令前后各盘点一次；首个完整盘点在 `.ai-bridge/workspace-layout-baseline-v1.json` 原子冻结名称与类型，后续不自动扩展。现行 `runtime/state.sqlite` 及其正常 sidecar、现役 data/reports/manifest/控制目录和具名工具目录保留，未来迁移必须另验，不双写。

现有违例 `WARN_LEGACY` 不阻断正常命令；已确认新增或类型变更 `FAIL`，扫描或基线读取不完整 `UNVERIFIED`，两者只影响当前质量验收、不提前中断已启动的子命令或覆盖真实失败/取消/超时。回执区分本次命令前已存在的跨调用新增与本次前后新增，不将时间差分当成writer归属；冻结基线不是自动白名单，不能据此删除任何文件。保留全部有界元数据于既有 result.json，传输仅摘要。实际目录扫描为两次观测，不是文件系统原子快照；无法检测同名同类型的所有内容替换或任意外部写入，不是沙箱或生产投研门。

现有 `check_repository.py` 的 staged/merge-base 入口复用同一策略，从目标 Git 版本读取政策，以树/index 路径及mode差分捕获 checkout 前已存在的新增违规（含类型改变）；旧违规未扩大不阻断。原私有路径/凭据/blob及复杂度检查仍独立守各自不变量，不重复物理扫描。现有 CI 与 pre-commit 原位消费，不新增工作流/调度器。质量输入闭包含守卫代码和配置。`.scratchpad` 与 `.ai-bridge` 现有自管/宿主输出继续沿既有回收；项目质量命令的临时执行目录和缓存已归入 `runtime/runs/quality-<run>` 与 `runtime/cache/quality/<run>`；历史违例按实际归属和引用逐项处置，不自动纳入白名单。

## 两条生命周期通道

### 正式事实通道

`storage-lifecycle-plan` 读取现有索引和受控目录，输出候选类别、字节、引用状态和原因，并把 exact plan 持久化到现有 SQLite。`plan_id` 由政策、候选内容和扫描状态计算，不包含生成时间，因此相同状态可稳定恢复。

`storage-lifecycle-audit` 从 SQLite 读取同一个 plan 并重新校验内容哈希。路径越界或“已引用但标记删除”属于阻断缺陷；达到 scan limit 只记录 `SCAN_TRUNCATED`，允许后续以有界批次继续推进。

正式文件扫描按根内相对路径的目录分量顺序遍历，`scan_limit` 限制每类每批新访问的条目数（文件和目录，外加必要的祖先检查和一项探路），不把大量空目录视为免费工作。`file_scan_progress.next_after` 非空时可用 `storage-lifecycle-plan --continue-from <plan_id>` 读取已保存的精确计划并生成后续批次，仅恢复尚未扫完的文件类别，不把前一页的树候选重复纳入删除集合。游标与不完整类别参与计划内容身份；无进度字段的旧计划身份保持兼容。游标文件被删除不影响续扫，已越过的子树不会重新下降；同一宽目录仍可能需要枚举名称以取得有序子集，非硬墙钟保证。权限/重定向/读取异常保留 `incomplete_categories`，即使没有剩余游标也不称完整覆盖。续扫不是冻结文件系统快照，新写入游标之前的条目在下一次新扫描处理；所有候选仍逐批按原安全规则确认与复核。水位保留原有独立有界测量口径，不从分页候选反推总量。自动整树回收不改变。

`storage-lifecycle-run --confirm` 才删除 ObjectStore orphan、runtime/tmp、report staging/output、日志备份等文件级候选。执行前再次读取实时引用，并检查路径、文件大小和 mtime；对象后来被引用、报告后来被发布、staging 恢复为活动状态、文件被改写、文件已消失或 Windows 锁定都会跳过。对象引用集合的跨表扫描在同一个有界 SQLite 读事务内完成，扫描结束释放读事务和连接，不持写锁，避免扫描期间跨表迁移的有效引用被遗漏；正式对象候选要求精确符合 ObjectStore 的 SHA-256 分片路径；确认删除时流式复算内容哈希并复核普通文件身份及重定向，错分片、内容不符或无法读取的对象保护，独立合规候选照常处理。伪造可删除错路径计划仍按原 audit 拒绝。校验仅在显式对象回收触发，不进入正常投研路径，不新增状态表或全局门。绑定对象生命周期后，发布者用现有 SQLite 持久认领覆盖 put 至 register 的窗口；跨进程生产者须显式交接 publication owner，线程/异步上下文复制不能继承另一执行所有者的写权限。StateStore 仅允许同一数据库、同一执行所有者显式借用当前写事务，GC 使用独立持久事务，不借用尚未提交的业务事务。GC 的一致引用快照由真实业务引用和外部提交变化决定，自己的认领/结束协调记录不使每个候选重扫全库；新增业务引用仍触发重新校验。Windows 的读取、完整性复算与删除均绑定同一已验证原生句柄，删除后确认原路径已消失。此为已实现的协议能力；BaoStock 的实际物理发送计量与子进程 publication owner 交接仍未闭合，正式 CAS GC 当前禁止启用，不能把隔离验证称为已激活。

### Ephemeral 自动通道

`storage-lifecycle-auto` 只生成明确列入 `_AUTO_TREE_CATEGORIES` 的整树候选；默认 dry-run，`--apply` 才执行。对于一般任务临时目录采用显式 `.cleanup-ready` 归属证明；质量测试产生的 `quality-<run-id>` 目录还可依据相同 run-id 的完整 `result.json` 终态回执判定归属，在计划与执行间再次核验。它不会将 ObjectStore、正式报告、SQLite state、Artifact/SourceSnapshot/Evidence 或用户状态放入这一自动整树删除集合；正式对象继续使用既有引用审计及单独的对象级 GC。

当前自动类别：

- `.ai-bridge/quality-runs/<run>/tmp`：覆盖主工作树和已注册 `runtime/worktrees/*` 内相同精确目录；同级已有可核实终态 `result.json` 时按配置 TTL 回收；缺少 result 不能仅凭年龄删除，须超过 orphan grace，并核实 owner、PID 创建时间和进程已退出。归属或存活状态 UNKNOWN 时继续保护。候选扫描在测量前即拒绝 `.ai-bridge`、`quality-runs`、run root 或 `tmp` 任一层的 symlink/junction，删除前仍重复执行路径边界与整树快照校验；`result.json`、`junit.xml`、`output.log` 等回执由同一策略的期限、最近结果数量和活跃引用保护管理，不无限保留。
- `runtime/longrun` 内的 `pytest*`、`cache-*`、`process-tmp`、`tmp*`：24 小时 TTL，按 owned tree 删除；authority receipt、checkpoint、正式输出等不按目录整体删除。
- `runtime/worktrees/*`：48 小时 TTL，并且必须不在 Git 自身 `.git/worktrees/*/gitdir` 注册集合中。计划后若重新注册，执行时再次保护。
- runtime 根级 `pytest-*`、`uv-cache-*`：24 小时 TTL。
- `.ai-bridge/tmp*`：24 小时 TTL。
- `.scratchpad/<任务ID>`：统一临时区。一般目录只有任务主动创建 `.cleanup-ready` 标记、整树超过配置 TTL 且计划后内容未变化才可回收；特殊 `quality-<run-id>` 目录需匹配已终态质量回执，并在执行时重新验证。未能验证归属的活动/未知文件保持保护。正常结束的测试 tmp 在确认所属进程树已回收后由 quality runner 立即清理；审核后的 scratch/cache 走现有 reviewed-scratch 通道。对项目根工具缓存和策略列明的 bridge 历史直接子目录，仅接受绑定项目、路径与审核任务的结构化 `.cleanup-ready`。计划与执行均核查当前文档、未结束任务引用和子树 owner 的 PID／创建时间；嵌套控制状态、路径重定向、快照不完整或指纹变化均保留。未加标记的现场按原样保留，单独出现缓存标签不能代替归属审核。所有整树候选在计划和执行时检查子树中的运行所有者及工作区控制目录。已验终态的质量测试沙箱可含临时数据库样本；历史 longrun/runtime 测试树中的数据库还须有绑定项目、路径与审核任务的结构化处置标记，不能仅凭 pytest 目录名及年龄删除。普通目录内的研究数据库与正式存储布局继续受保护。

大规模临时数据不再逐文件制造数十万候选；计划记录整树的字节数、文件数、目录数和最新 mtime，执行前重新测量。任一指标变化即 `CHANGED_SINCE_PLAN`，整树跳过。删除只消费已核验的完整条目清单，逐条核验目标及祖先身份，后序 unlink/rmdir，不递归吸收新增子项。Windows 打开句柄、目录变化或身份不符时，记录失败分支并继续其他独立安全分支。`StorageTreeRecovery` 在现有控制状态中保留原计划授权、根/祖先身份、凭据原字节和删除进度；末步失败后沿原授权恢复，不因凭据文件先被移除而把剩余树重新认作未知，也不扩大到后加文件。根目录、祖先、junction 和证明文件不得重定向。已完整盘点的非根 SYMLINK 叶子可通过 `FILE_OPEN_REPARSE_POINT` 句柄核对标签、目录属性、卷号和文件 ID 后删除链接自身，不读取或删除目标；同名替换或原路径未消失不记成功。Windows 目录枚举的大小不作为普通目录身份比较项；`.exe/.bat/.cmd/.com` 普通文件只在比较时屏蔽扩展名合成的执行位，其余 mode、大小、mtime、属性和完整文件身份保留。只记录本次实际可核验的删除量；未核并发变化记 `PARTIAL_TREE_REMOVAL_UNVERIFIED`。这些保证不替代进程所有权、活动性、引用或 TTL 核验。

## 已吸收知识的显式退役

`knowledge-sources-retire` 先生成只读计划；用户已授权的方法吸收任务使用 `--confirm` 后，按现役自足registry核验、来源身份和引用闭包删除已退役采集/蒸馏表的冗余行，再交同一个生命周期服务回收精确对象集合。SQL变更以事务和外键复核收束；物理回收失败可用已登记manifest经 `knowledge-sources-dispose` 续接，不重新创建原文冷备份。

来源ID决定归属，相同文件hash不把官方来源或无关私有文档纳入清理。存活工件里的类型化ID和实际外键保护必要行，共用响应头等子对象只保留其字节；hash、SHA和JSON中的当前引用在回收前重新读取。自足方法中的出处定位不重新变成全量原文依赖。保留方法正文、必要来源定位、删除回执及当前研究/财务/账本的最小依赖。

已确认归属的历史 `runtime/archive/knowledge-history/<id>` 可用结构化处置标记走现有reviewed-scratch通道；未知档案不得仅按名字删除。Parquet知识镜像、审阅输入和媒体临时副本也须核实际消费者及归属后收束，不以“已删除SQLite行”冒称所有原始冗余已清空。根目录用户主动保存的原文不属于系统SourceItem副本。

## 自动调度与预算

自动清理钩子位于已有单实例 `continuous-monitor-daemon`，不新增第二个 daemon。版本化策略默认每 6 小时检查一次、单次自动删除预算 20 GiB；配置 enabled 不代表宿主进程实际在运行，是否执行以现役 PID/进程身份和本周期回执核定。cleanup 异常属于 housekeeping 故障，不允许拖垮 Continuous Monitor；下一周期从新 plan 重新审计后再尝试。

当完整且已通过归属/引用核验的普通临时树大于整轮预算时，在原树候选上记录有界 `tree_file_batch`（本批上限、逻辑字节、文件数及选中条目指纹），从完整快照按相对路径确定性选择可独立删除的普通文件。计划身份包含分批合同，原无分批字段的计划身份兼容。执行复核整树及批次身份，沿同一已核验条目删除路径处理本批，保留目录和处置凭据，下一周期遵守现有TTL和审核重新计划。不同树共用原单轮预算；不把仅剩本轮预算不足、单文件过大或不能独立删除的对象强行拆开。仅限任务scratch、质量tmp、longrun/runtime测试临时树、bridge tmp及重复类别识别的直接任务scratch；工作树、质量证据、知识档案、正式对象、含数据库文件族/控制状态或未完整扫描的树保持原保护。执行只计实际可核验的本批减少量，未知并发变化保留原失败语义，不保证物理磁盘字节释放或文件系统原子性。

质量 runner 的 Import Linter 默认缓存通过其原生 `--cache-dir` 归入该次 `runtime/cache/quality/<run>/import-linter`，保留显式 `--no-cache`；用户指定缓存仍须符合项目路径与重定向检查。缓存路径重定向在启动工作进程前拒绝，不先生成运行现场。进程已回收后，runner 清理自身 tmp/cache；无法确认终态的现场保留 owner 与错误原因，不伪报清理成功。旧根工具缓存仍须依据可核实生成器、精确条目身份、当前引用、处置标记及原生命周期审计逐项退休。

`storage-lifecycle-auto --apply` 仍可人工立即执行，适合磁盘水位告警后的受控收口。

## 保留与备份原则

仓库不再把“完整测试文件系统”当作长期备份。长期可追溯性依赖 Git、SQLite append-only 状态、ObjectStore 内容寻址对象、Artifact/报告 manifest，以及小体积测试/Agent 回执；pytest basetemp、cache、临时 worktree 和重复 runtime 副本属于可再生执行现场。

`runtime/backups` 不是当前主要占用源；备份治理重点是阻止同一测试输入在多个临时 runtime/worktree 中长期复制。ObjectStore 已按 SHA-256 内容寻址去重，不允许为了“多一份保险”复制成平行对象库。

用户选择的桌面/自定义报告目录不由生命周期自动删除。

交接生产者覆盖更新 `current-plan.md`、`agent-status.md` 和 `codex-status.md` 当前快照，完成事项迁入现役文档或既有事件日志，不在当前快照追加整段历史。清理引用按路径边界匹配，兄弟目录名共享前缀不构成引用；真实子路径、绝对路径和有效回执身份仍保护。旧 durable 任务只有核对独有义务及替代完成记录后，才通过宿主接口标记被接替或取消；不按年龄伪造完成，也不改写历史业务状态。

原子写入遗留、一次性补丁和重复验证计划同样属于生产者应收束的临时输出。生产者完成或取消后清理自己未提交的临时写入；桥接控制目录不能整体删除。遗漏回收须核实正式记录完整且已终态、原写入进程和锁均不活动、精确路径无当前引用及文件hash，再移入已审定scratch并走同一GC。重复计划须保留有效审计引用和经字节核验的替代内容，不能仅按文件名中的final或年代删除。相关规则不足应修正生产者或现役生命周期说明，避免只清一次现场。

## 水位

`configs/storage_lifecycle.yaml` 同时维护逻辑类别与卷级水位：

- runtime warning / critical：16 GiB / 32 GiB；
- ephemeral warning / critical：4 GiB / 8 GiB；
- D: 可用空间 warning / critical：40 GiB / 20 GiB；
- ObjectStore、report、runtime/tmp 保留独立 warning。

`operations-slo-report` 使用有界目录快照统计 runtime、ObjectStore、临时目录和报告。快照默认最多计入 100,000 个条目；枚举每个目录最多多读一个条目探测超限，在剩余预算内的完整目录才排序生成指纹。超过上限或遇到读错误时，已观察数量只代表下界，不能证明完整覆盖或作为删除依据。水位产生 PASS/WARN 和 finding code。

## 安全不变量

- 正式 SourceSnapshot/Evidence、Artifact、报告 manifest、账本和 user state 不属于自动删除候选。
- tree candidate 必须落在配置允许的 owned root 且名称匹配对应 pattern。
- active Git worktree、未终态 quality run 和 plan 后发生变化的树必须跳过。
- 自动通道只接受 TREE 类型的 ephemeral category；正式类别被伪造成 TREE、或 ephemeral 类别被伪造成 FILE 时 audit fail closed。
- 手工正式事实通道继续保留 plan → audit → explicit confirm，不因自动清理而放宽。
- AUDIT/EXECUTION 回执使用确定性语义 `run_id`，同一身份若字段漂移则 fail closed。

## 项目 Python 与 SQLite 运行基线

2026-12-05，项目 `.venv` 已实际绑定 `runtime/tool-environments/cpython-3.12.16-20261201` 中的完整 CPython 3.12.16 构建，加载 SQLite 3.54.1。启用前按原清单逐件核对3461个文件、151182100字节；启用后通过实际进程读取 SQLite 动态库及扩展路径和哈希，106项已安装依赖的名称/版本指纹前后相同，`uv pip check`通过。现有 `uv.lock` 和外部 Python 安装未改写，本次启用未打开生产数据库。

来源为 [Astral python-build-standalone 20261201](https://github.com/astral-sh/python-build-standalone/releases/tag/20261201)。原七项隔离资格回执保存在 `runtime/tool-environments/astock-python-qualification.json`（SHA-256 `888ae239aea1191a99f3cd0bfc7e1b8b5cb966b6f94a05f68bf95e8c6a68fc76`）；现役启用及依赖比对回执为 `runtime/tool-environments/astock-active-runtime.json`。二者属于当前工具环境的最小可复核证据。旧下载包与隔离现场还受到准备阶段旧版 owner 的祖先保护；仅证明收据重复或增加子目录处置标记不足以回收。保留复现实验脚本及当前现场，待正式归属协议可识别其来源、无活动消费者且重新通过计划审计后，才沿生命周期处置。

后续维护使用项目 `.venv\Scripts\python.exe -B`；迁移、连接与恢复行为仍须按影响范围验证。重建环境时使用明确的已合格解释器路径和现有锁定依赖，核实实际加载位置，避免单独替换 SQLite DLL 或把环境目录搬家当成完成迁移。[Python 官方说明](https://docs.python.org/3.12/library/venv.html)将虚拟环境视为可重建而非可移动的目录；本次以 [uv 原生环境命令](https://docs.astral.sh/uv/reference/cli/#uv-venv)重建环境绑定并保留、复核原依赖。环境启用证据与业务功能及整请求资源验收分别记录。

## 回滚

关闭 `automation.enabled` 即可停止 daemon 自动清理而保留 dry-run/audit；撤回 `storage-lifecycle-auto` 和 tree retention 实现后，原有 ObjectStore/report/log 生命周期仍可独立工作。0065 继续只承载生命周期 plan/audit/SLO 回执，不迁移或重写正式事实。
