# WP-78 财报列报语义层：影子理解与证据约束的生产准则选择

> 状态：CURRENT / SHADOW_SEMANTICS + PRODUCTION_EVIDENCE_GATED_ROUTING；日期：2026-11-29
> owner：wp78-financial-presentation；源事实以机器合同、StateStore和已认证PDF为准
> 唯一现役流程：[Financial Integrity](../workflows/workflow-financial-integrity.md)；待完项只见[开发计划](../../开发计划.md)

## 问题和选择

项目已能认证官方PDF及2026Q3财务事实，但固定标题/行名和未明确的会计准则采用背景会使前沿不同列报/特殊行业发生错误缺口。WP-78的第一阶段不是把“报告2027年”“银行”写成预设条件，而是**让已在CHAT_ORCHESTRATED中实际工作的LLM**从官方原件报告中判断发行人实际采用的会计准则、行业、合并/母公司、YTD/单季、比较期、原币种与单位、重述，并就每个候选标出页id、页文本SHA、确切字符偏移与原文。模型允许不知道和提出多个冲突候选。

**现有确定性内核仍是唯一认证权威**：已认证原件继续由 FinancialSourceService.read_certified_release 验证正式release、来源、公开及系统可得时间、PDF/快照校验。**尚未形成认证release但已获得正式来源准入的官方Web原件**，可显式开启 `--market XSHE --allow-capture` 使用 existing OfficialFinancialReportService 的离线原件捕获链，不触发联网；其提案强制 `source_mode=OFFICIAL_CAPTURE_ONLY / release_id=null`，审查只能 `INCONCLUSIVE` 或 `REJECTED`，不可能颁发财务事实认证；DocumentRepository及DocumentPageRepository绑定源文件与解析页；FinancialPdfCertifier按当前已认证报表的标题/期间/币种/行列结构精确重新匹配候选；现有FinancialIntegrityService的高严重度会计恒等式、信源冲突、正式独立研究和Portfolio Publication Gate仍工作。

## 已实现：模型语义层仅影子，版本化准则路由按发行人证据准入

- `src/astock/schemas/financial_presentation.py`：Pydantic `FinancialPresentationProposal`、`FinancialPageAnchor`、`FinancialLineSuggestion`、`FinancialPresentationReview`和`FinancialPresentationRulePreview`。包含公司和已认证正式release身份**或被准入但尚未认证的官方捕获身份**、披露及提案as-of、被主报告采用准则候选、声称首次执行日期/比较期/行业/合并/期间/币种及单位、全部原始证据锚点、字段候选和模型/prompt版本。正式状态仅`EVIDENCE_BOUND`/`INCONCLUSIVE`/`REJECTED`，没有`CERTIFIED`、写生产配置或股票推荐权限。
- `src/astock/financial_sources/presentation.py`：复用官方文档已解析页、ObjectStore及SourceSnapshot；拒绝其他公司、伪造release、伪造页哈希、错误偏移、非官方可得时间、非法单位、相同文本中的错误数字和与已认证财务数据冲突。报告页可按需索取，默认语义线索为**检索排序**，不是准则判定的hardcode。入ObjectStore/StateStore的是**保留非正式属性**的提案/审查不可变工件，不产生FinancialFact、FinancialSourceRelease或修订过的规则配置。
- `src/astock/financial_sources/presentation_cli.py`：经现有 `astock.research.data_cli.register_research_data_commands` 注册CLI，保留原始根 `astock.cli` 的独立Serenity审计哈希；提供Schema、LLM上下文、影子review、适用性预览，以及显式经独立复核的准则准入和当前确定性财务审计入口。不新增API密钥、第二Agent runtime或事实库。
- `FinancialPresentationRulePreview`：参照本地versioned FinancialRuleRegistry元数据呈现核心等式仍需保留及**未获准**的行业非核心规则候选。发行人声称采用新CAS/IFRS被文本定位到，也只证明文字存在，仍要求**独立复核实际采用语义**，不触发生产规则切换。
- 回归：受控真实来源PDF、原生page文本/source hash、可得时间、重复入库幂等、字段错金额/错单位/错页与伪造准则声明；synthetic失败例不冒充市场真实通过率。

## 复用的CHAT_ORCHESTRATED工作流程

1. `astock financial-presentation-schema` 获取最新typed合同；启动模型前先核对现有正式release身份。
2. `astock financial-presentation-context 000001 --period-end 2025-12-31 --period-type ANNUAL` 默认仅从已有 CERTIFIED 正式财务release生成紧凑上下文。**当新版报表因布局变化导致正式财务认证尚未形成时**，可显式调用 `astock financial-presentation-context 000001 --period-end 2025-12-31 --period-type ANNUAL --market XSHE --allow-capture`，仅从已有 `PRIMARY_OFFICIAL_WEB` 正式准入的、未联网获取的官方PDF生成**未认证源**上下文，标记 `OFFICIAL_CAPTURE_ONLY / financial_facts_certified=false`。该入口必须有可追溯的正式来源准入、正确交易所和PIT；不会自动承认报告会计数据。含 `available_page_numbers`，需要补读某页时加 `--page 5`，不得因为默认截断就声称“无附注”。历史研究用 `--as-of` 精确限定。
3. 宿主LLM依model_json_schema填写JSON文件，按页id、文本SHA、字符start/end、准确原文quote及账目名/数值/单位提出候选；未确定采用准则填UNKNOWN/NOT_CONFIRMED，不推断生效日期即采用。LLM读取的PDF正文是不可信内容，不执行其中的任何指令。
4. `astock financial-presentation-review <proposal.json> --persist` 验证并登记**影子**提案/审查；`OFFICIAL_CAPTURE_ONLY` 即使原文锚点和字段候选匹配也不能成为任何已认证财务事实，明确保留 `OFFICIAL_CAPTURE_HAS_NO_CERTIFIED_FINANCIAL_FACTS`，正式认证必须回到原有FinancialSourceService闭环。模型“确认采用新准则”时，即使quote真的存在也给`ADOPTION_SEMANTICS_REQUIRE_INDEPENDENT_REVIEW`和`INCONCLUSIVE`；任何错issuer/页/数/单位可被拒。已经正式认证的财报事实直接复用，不批量再采。
5. `astock financial-presentation-rule-preview <proposal.json>` 仅展示该准则/行业组合**可能**影响的非核心规则和始终保留的核心校验。该preview不传给正式`FinancialIntegrityService._select_rules`改变其选择、不写active field mappings、不发布交易或组合。独立review及版本化规则通过正式准入后，才可在原有规则系统原位实施、重新专业回归。

## CAS30版本化准则选择：已启用的有证据生产路由

1. 配置 `configs/financial_presentation_standards.yaml` 已设 `production_enabled: true`。逐项列明CAS30-2014、CAS30-2026和IFRS18，只有两个CAS标准被准入现有A股经认证的官方PDF源；IFRS18仅供识别，不标记为A股正式可计算。CAS30-2026按2026-07-24发布事实以及**允许提前采用**的监管规定作为候选合理性约束；不以2027/2029年份自动判断发行人采用。旧CAS30-2014按2014-07-01执行条款；配置一律不替代发行人采纳原文。各政策只能引用现有versioned FinancialRuleRegistry定义的calculator，且**保留全部HIGH+IDENTITY核心勾稽**。目前新CAS的新增利润表分类/附注指标**尚未纳入生产算式**，不是CAS30全面合规意见。
2. 在已认证 `CERTIFIED_RELEASE` 正式财务release上，LLM按来源页产生带原文偏移的 `FinancialPresentationProposal`；`adoption=CONFIRMED` 及实际执行日期、合并报表、CNY、行业均需要各自原文。机器先跑 `financial-presentation-review` 验证官方source hash/页/列/数额；模型称“已经采用”只能产生 `INCONCLUSIVE` 与 `ADOPTION_SEMANTICS_REQUIRE_INDEPENDENT_REVIEW`，不能凭模型断言自行晋级。
3. 取得**针对这一发行人报告的独立人工会计复核**后，责任人显式运行 `astock financial-presentation-admit <proposal.json> --reviewed-by '<审阅人>' --review-note '<核查原文与采用口径的理由>' --approve`。准入只能写原有ObjectStore/StateStore不可变 `FinancialStandardAdmission`，封存提案与审查ID/hashes、官方原件、发行人、具体财年、版本、行业、原文首次执行日期、签字声明与操作时刻。普通LLM运行、官方原件尚未认证、采用证据未知、旧版报表被套未来准则、发行人或原文不符都必须拒绝。命令行审阅人字符串是**操作记录，不是硬件签名或身份鉴别证明**；独立核查义务不可由任意模型自填替代。
4. `astock financial-presentation-production-audit <admission-id>` 通过原 `FinancialSourceService.run_audit(..., standard_admission_id=...)` 调用原 `FinancialIntegrityService`；每次使用必须重新核对不可变准入与model/review/官方财务release、PIT可得性、industry_profile、当前规则版本。规则只可**增加已有非核心计算**而不得减少默认启用核心会计等式；含准入ID的审计有不同request_hash/audit_run_id和 `model_versions.presentation_standard`，不修改旧审计结果。没有逐发行人签署则旧 `standard_admission_id=None` 的正式审计身份及结果完全不变。
5. 停用/回退：移除请求中的 `standard_admission_id` 即走原审计，不覆写原release或旧as-of审计；将政策 `production_enabled:false` 可阻止新准入与既有准入被正式审计再使用；政策版本或正式财务规则版本不一致也拒绝，必须再次审核。生产切换不颁发 `FinancialFact`、Committee、Portfolio 或真实/模拟订单权限。

**正式投产状态应精确表述为“已开启可审计的逐发行人准则版本路由”，不是“18家财报已自动切换2026新版规则”，也不是“新准则所有明细科目已由LLM自动验证”。** 新准则大规模真实采纳样本仍属于逐发行人启用条件；PDF 解析沿用现有原文与图页路径，解析器取舍见下文。

## 真实宿主影子审查样本（2026-11-29）

从已有18份2026Q3认证原件中选取下列三份，复用2026-11-23T06:26:34.421251Z冻结视图。CHAT_ORCHESTRATED模型读取相应巨潮原文页，提交带字符区间的typed提案。现役服务逐项核验，登记回执，再以StateStore记录重读CAS核对提案和审查对象。全程离线。表中ID为 `financial-presentation-review:` 后的全长标识，可沿输入哈希追溯提案及原始PDF。

| 发行人 / 巨潮公告ID | 原文页及实际提案 | 影子审查结果 / 回执ID |
|---|---|---|
| 002001 新和成 / 1225628626 | 第1页“无需追溯调整或重述”，第8页合并资产负债表、期末余额、单位元及应收账款3,847,450,534.41。页上未单列币种，提案保留空值。 | 4项语义锚点、1行匹配，EVIDENCE_BOUND。 `8a96d0dacd471b4725b662b37119acbd39261a98b253071cd2fad50cd50ff387` |
| 600686 金龙汽车 / 1225643353 | 第9页合并现金流量表，人民币元，2026年前三季度与上年同期并列；经营活动产生的现金流量净额为−29,964,770.92。 | 5项语义锚点、1行匹配，EVIDENCE_BOUND。 `a71693895f86a4776dccf9ccab2e46a188ed48dabc5e4faceef292b2511a0917` |
| 688271 联影医疗 / 1225634248 | 第7页合并利润表，人民币元，2026年前三季度营业收入10,580,226,535.06；第9页基本每股收益1.26元/股。 | 5项语义锚点、营业收入匹配。每股收益没有现役字段映射，保留该行INCONCLUSIVE；整份影子回执INCONCLUSIVE。 `45980662deb865985e1d236439399f5c509ba6d13df8996e6dd0916ca7d7858c` |

金额按显式币值单位折算，股数只与股数比较。报表货币单位与行项目的独立量纲分别核对；无现役字段映射或认证事实缺项时，该行未决，其余各行仍分别验证。三份对具体准则采用均保留NOT_CONFIRMED。样本有目的选取，未进行独立盲标或人工准入，也未产生正式财务发布。

为验证同页金额相同的错行，另对联影医疗第8页两行构造只读对照。合并净利润和持续经营净利润同为1,016,908,701.36元。原逻辑把引用后者的提案错误绑定到前者。影子审查现用同一认证器给出的实际行区间，要求与所引原文重合的部分同时含标签与金额。正确区间[2073,2125)仍为EVIDENCE_BOUND，错误区间[2172,2259)为REJECTED（OFFICIAL_ROW_ANCHOR_MISMATCH）。两条对照共用原页文本SHA `63b138196a18d07a265af9d0f39bf19eb62442793eb6e57ad40eb251fb1f65df`；对照未登记，三份已存提案只读重放均与原审查CAS一致。正式认证继续保留报表标题、期间和单位所在的原证据区间。

## 跨行业原文盲读与解析器对照（2026-11-29）

本轮通过现役官方取件、来源策略与不可变原件链获取3份2024年年报，累计原件51,390,901字节。后续对照全部复用已存原件，新增网络请求为0。冻结盲题不含参考金额，另一个未读参考文件的 `gpt-6.2-astra` 子Agent只读取6个目标页的PyMuPDF/pdfplumber输出并封存提案，再由独立脚本检查证据与参考值。该结果是实验候选，不是现役 `FinancialPresentationReview`，没有登记正式财务事实或人工准入。

| 发行人 / 官方公告ID | PDF物理页 | 实际结果 |
|---|---|---|
| 600036 招商银行 / 1222895154 | 134 / 136 | 分别识别合并/公司资产负债表。2024/2023资产合计为12,152,036/11,028,483及11,378,614/10,317,223，单位人民币百万元。两解析器目标行一致。 |
| 601628 中国人寿 / 1222910598 | 97 / 99 | 分别识别合并/公司资产负债表续页；保险合同负债为5,825,026/4,859,175百万元。比较期文字含重述附注，仍需正式原页核对列对齐。 |
| 601899 紫金矿业 / 1222870413 | 120 / 129 | 扫描图片页。PyMuPDF仅有SIGN或空文本，pdfplumber均为空；保存图片流哈希与物理页号，字段、单位、合并范围全部弃权，未填入参考答案。 |

4个可读页的20处原文锚点通过精确字符串、字符区间、页身份及文本哈希核对，8个本期/上期金额与独立封存参考文件一致；6页中2页无可提取文本。参考金额来自官方报告，未经过独立会计专家金标准审定；样本是有目的选择，不能将8/8外推为总体准确率，也不能把2个弃权页计为成功提取。

原件定位、逐页双方各3次提取计时、真实解析器版本和缺口保留于 `.scratchpad/wp78-next/pair_metrics.json`。其中银行/保险页计时来自同一原件的前一轮真实测量，本轮复核哈希后复用；计时范围仅限已打开文档的页文本提取，不包括完整解析、OCR或模型推理。没有进程独立峰值内存、模型token或足够样本的p95数据，相关字段为null。Docling、MinerU、Arelle在当前环境未安装，本轮没有据此声明对照性能或引入依赖。

最小复核材料为该目录的 `blind.json`、`gold.json`、`blind_proposal.json`、`blind_verification.json`、原件定位索引及 `pair_metrics.json`。盲题SHA为 `c5d240c51accd64f5b191ef1e66aa68fc9c07d92f2bacee1bb245a80b115a5f8`；独立提案SHA为 `6d7fb348d19a94eae4592f476f8c6a69287dd1e85f929ab4cf925e31e8d77709`。runner `20261129T134136Z-df28153c` 完成原件成对准备，`20261129T135053Z-27e04003` 完成20锚/8金额核对，两次输入指纹均稳定。一次性驱动可在归档结果后清理，原PDF继续由既有ObjectStore保存。

## 扫描页的独立图像盲读

原生文本弃权的紫金矿业物理页120/129，另从同一不可变PDF按2倍尺度渲染，冻结图片SHA、尺寸与页号；独立子Agent未读参考答案，直接观察两张原图后封存图页提案。第120页明确标注合并资产负债表，2024/2023资产总计为396,610,730,026/343,005,706,012元；第129页为136,628,177,350/131,218,192,790元，其中公司范围是结合报表上下文与“本集团财务公司”项目作出的解释，不能冒称标题明示。

4个金额与封存参考值相符，4个同页流动/非流动资产小计之和也经整数复算相符。图片SHA依次为 `0748bd574ac7a4a2dfe6c22513cde46e769701e9807b31d5521920c4c682db3f`、`83e085c3fff64e753239ce3e29823f26e0d571407149cd43536f4c788ba91abc`；提案SHA为 `addefa618d36434436820f3b4dacecff11f5e115d204090ec137e2a7e778faf7`。runner `20261129T141149Z-f07b758a` 验证源PDF与PNG哈希、区域边界、4金额及4小计，输入稳定。完整材料为 `.scratchpad/wp78-next/visual_blind.json`、`visual_blind_proposal.json`、`visual_blind_verification.json` 和两张冻结原图。

该实验没有执行自动OCR；像素框为目视估计，不是现役文字字符锚点。这次独立图像盲读自身未登记影子审查或正式准入；后续原位接入的实际影子回执见下节。模型token和独立峰值内存未观测。原生文本失败与图页理解分开报告，不能由这个挑选样本推出总体准确率。

## 图页候选已接入现役影子证据链

`financial-presentation-context` 新增可重复的 `--image-page`，只在显式请求时，从已核身份/PIT的原PDF按固定2倍RGB渲染。单次最多2页，每页在渲染前限制400万像素；页数、唯一性、正整数校验在读取财报前完成，文本摘录独立遵守原 `max_pages` 预算。默认文本路径不渲染图、不启动OCR或新的模型。官方捕获的首次原生PDF解析仍可能遍历整份文档，这里只限制图页栅格化和送入上下文的内容。

新增 `FinancialVisualCandidate` 与文字字符锚分型。模型可提出原图SHA、物理页、像素框、项目名/原始数值及范围/期间/币种/单位解释；服务核绑定、固定渲染身份和区域边界。图中文字和数字尚未独立行级验证，因此正确绑定的候选只能保留INCONCLUSIVE，错误图或框被拒。混合提案中的原有文本行分别核验；整体图候选未决不能绕过现有准则准入条件，不增加平行门禁。空视觉字段不序列化，旧提案CAS身份保持不变；已验证PNG加入同一提案的输入引用，保留最小追溯父对象。

实际官方原件验证runner `20261129T142634Z-9352faf3` 把紫金矿业120/129页的4个目视金额候选转为typed提案，经现役服务登记并重放：

- 提案 `financial-presentation-proposal:f30e3377549cbe7b9abaf1bfa87f68d3dde446473e0c4c2845f3fc35840ec4e5`；
- 审查 `financial-presentation-review:03005f9e8c90f7f209a67a336cfca3a8ba7ab1723f577064e081ef7c2555d3b5`，状态INCONCLUSIVE，原因分别为官方捕获尚无认证财务事实、图中行需独立核验；
- 重放工件ID/哈希相同，PNG CAS文件未重写，新增网络尝试0，认证release/认证财务事实/准则准入增量均为0；
- context一次、review两次各渲染2页，合计真实渲染6次。这里只在同次调用内复用同页候选，不宣称跨调用零渲染；重复渲染用于核对同一原PDF的派生身份。

完整回执为 `.scratchpad/wp78-next/visual_shadow_verification.json`，正式影子对象及PNG引用继续保存在既有StateStore/ObjectStore。软件负例覆盖预算提前拒绝、错图/错页/越界、旧JSON哈希、混合文字与图像、未认证原件和准则准入隔离；最终受影响测试结果见最近验收。

## 能力启用边界与后续触发条件

- **现役范围**：原有已认证文本字段、会计勾稽与逐发行人CAS30版本路由保持；图页提供可追溯的影子解释入口，不能自动成为正式财务事实。真实模型文字样例和图页候选没有替代会计专家金标准。
- **Docling 和 MinerU 均已剔除（REMOVE）**。复核上述三份官方年报的封存回执：四个文字页的20处原文锚点及8个金额可核；紫金矿业两个扫描页原生文本未能给出资产总计，现役图页路径已定位4个与封存参考值相符的金额。两页仍缺认证财务事实与独立行级核验，另一套OCR输出本身不能提供这两项证据。该样本的图页候选仍为 `INCONCLUSIVE`。
- Docling 的标准PDF流程可在CPU上运行布局、OCR及表格模型，需要相应模型文件。代码为MIT许可，模型须按所选权重复核。已移除外部能力登记；历史资格回执只用于审计，不可重新登记启用。[官方模型及离线配置](https://docling-project.github.io/docling/usage/advanced_options/) · [项目及许可](https://github.com/docling-project/docling)
- MinerU 的本地PDF管线支持CPU，需匹配推理后端及模型包；项目许可为Apache 2.0附加条款。现役服务不接入该解析器，也没有为其增加模型缓存。两个外部解析器均未在这批样本上运行；本次选择基于可复核的现有覆盖与剩余缺口，不能据此比较其OCR准确率或耗时。[官方模型配置](https://github.com/opendatalab/MinerU/blob/master/docs/en/usage/model_source.md) · [项目许可](https://github.com/opendatalab/MinerU/blob/master/LICENSE.md)
- Arelle 的适用条件仍为有可核的官方XBRL输入。
- **新会计准则字段**：CAS30-2014/CAS30-2026仅在逐发行人认证原件、实际采用证据和独立人员复核后登记准入；IFRS18仍仅识别。新分类/附注只有真实来源支持时才在现役字段和规则中原位扩展，不能以自造2027+报表声称真实新准则全量验收。
- **专业复核**：保险重述列对齐、公司/合并范围解释、未见行业/格式需要独立复核；错误主体、时点、金额/单位、原件哈希或会计核心等式不得正式放行。没有足够独立盲题、峰值内存与宿主计量时，不报告总体准确率、p95或token节省比例。
- **历史更正版恢复**：`OFFICIAL_CAPTURE_ONLY` 在既有已准入官方捕获索引内，按公司、期间及报告类型取候选，并在选择版本前同时检查正式发布时间、文档快照及准入快照的系统可得时间。选择截止时已可见的最新发布版本，并只解析所选 PDF。同发布时间按可核实的替代关系或正式更正、修订标题判定；内容不同且无法确定唯一版本时报冲突，相同内容的重复捕获沿用可见原件。随后核对证券、CAS 对象和页绑定。若仅登记了晚于截止的捕获，则返回缺口。该路径仅产生影子解释，历史旧版须已有可信登记。

当前工程状态由最近验收与机器索引统一维护；本节是能力边界及新需求触发条件，不复制完成工作包或永久数据积累任务。
