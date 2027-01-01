# 方法学校准说明（2026-12）

本文件记录 `data/seed/methodology.json` / `valuation_expert/method_routing.py` 在
2026-12 校准所依据的作者公开估值语料语料要点，公开仓库只保留规则摘要与段落主题，
不复制语料原文。

| 规则/分类 | 语料依据主题（段落位置约为语料母本行号） | 本次校准 |
|---|---|---|
| C2 高负债 | 非金融高负债企业不能碰；若参与必须 ROE>25%，并关注自由现金流/负债（约 146-153 行） | 新增 R2_0；保留含债 PE、净负债/利润年数检查 |
| C4 分红稳定 | 分红本身不改变市值，关键是利润与填权；股息率不能脱离利润下滑风险（约 383-399、1034-1036 行） | 修复 dividend_yield 输入（由分红除息日/行情计算）；利润稳定性改为多年口径；新增 R4_3 |
| C7 成长/终局 | 连续高增长不可线性外推；高增长消失会杀估值（约 215-218、307-315 行） | 优先年度/TTM 口径，避免单期低基数触发；新增 R7_5 |
| C3 产能驱动 | 产能/价格弹性推演（鹏辉/胜宏案例） | 关键词与 methodology.json 对齐，补齐 PCB |
| C5 事件驱动 | 新品/重组/订单等事件驱动（北汽蓝谷等案例） | 云端无新闻源时使用 stage0 事件或公告/业绩预告中的强事件词，避免“上市公司”误匹配 |
| C8 银行 | 银行利润可能是坏账；破产价 0.1PB，破净仍可能 0.3-0.5PB（约 1384-1412 行） | 保留 PB×普通股权益主锚与压力情景规则 |
| M2 区间宽度 | 作者在周期/成长终局推演中偏保守，但稳定公司不应机械扩宽 | 仅在主路径依赖高不确定终局/产能/周期推演时向外扩 ±50%；宽度≥4x 需在 cross/gaps 解释 |
| C0 通用型 | 不强行套用单一 PE 上限；高毛利品牌/消费公司避免被错误压到 12x | 维持通用五步框架与交叉验证 |

## 校准后验证

- 代表性路由单测：C0/C1/C2/C3/C4/C5/C6/C7/C8 见 `tests/test_method_routing.py`。
- 质量审计新增区间宽度、分区分布、时间戳、占位符、同业一致性指标，见 `scripts/audit_data.py`。
- 版本号：`methodology.json.methodology_version = "1.1-corpus-2026-12"`。


## 2026-12-25：进一步贴近原作者语料

- 新增 `valuation_expert/references/author-methodology-core.md`，在每次估值时始终优先加载作者总纲（好公司≠好股票、能力圈、安全边际/数倍空间、高负债ROE>25%、破净不是底、分红不等于价值、卖出三原则等）。
- 买点体系对齐原作者 M3：`midPoint = watchLine = baseCap / 总股本`；`buyZone = midPoint × 0.7`（统一口径，2027-01-01 按作者案例库校准：北汽蓝谷目标低端×0.7、赛力斯 0.68–0.7；原分红/银行/通用的 0.9 来自语录层表述，不作准则），且不低于 `fairLow`；`_prevalidate_fix` 之后用 `apply_author_buy_levels` 对齐，并新增对应单测。
- 参考文档抽取逻辑修复：保留“核心目标→建议骨架”之间的全部章节（包含同业比较的跨财年/TTM 对齐），之后单独保留“避坑”；优先加载作者总纲。
- `methodology.json` 新增 M6（好公司≠好股票）、M7（卖出三原则）、M8（能力圈/可验证性），版本 `1.2-author-levels-2026-12`。


## 2026-12-25：补齐历史估值分位与宏观利率数据

- 复用现有 `finance_api_url` 公开接口：
  - `RPT_VALUEANALYSIS_DET`：日频历史 PE_TTM/PB_MRQ/PS_TTM，计算当前估值在历史区间（约 2018 年至今）中的分位、中位数、P10/P90 和区间。
  - `RPTA_WEB_TREASURYYIELD`：中国 10 年期国债收益率（字段 `EMM00166466`，按历史日期核对过口径）。
  - `RPT_F10_FINANCE_MAINFINADATA`：年度历史从近 5 年扩展到近 10 年。
- `format_data_context()` 输出【历史估值分位】【宏观利率】区块；提示词要求 C1/C4/C7 优先引用真实历史分位与当前国债收益率，不编造历史、不沿用案例旧值。
- 数据获取仍复用现有 `GUZHI_ENDPOINTS_JSON` 中的 `finance_api_url`，不新增私有地址或密钥。


## 2026-12-25：C1 程序化周期 PB 锚（保证可复现）

- 新增 `valuation_expert/anchors.py`：
  - 用底座 `valuation_history.pb_mrq`（历史中位数/P90/最低）与近10年年度归母净利中位数、TTM 利润判断周期位置（high/mid/low）；
  - 自动输出 bear/base/bull PB 与对应市值、股价：高景气时 base PB = 历史中位×0.75，bear = min(历史最低, base×0.8)，bull = min(历史P90, base×1.5)；
  - 锚点同时注入 LLM 方法指令，并在 LLM 返回后按比例缩放 `scenarios.main` 各分部、覆盖 `bearCap/baseCap/bullCap`，保证同一底座重复运行的情景市值/fairRange/levels 可复现；
  - 极端 0.3~0.5PB 只作为压力测试写在 cross/traps，不作为 fairRange 常规下沿。
- 002001 实测（2026-12-25）：周期位置 high，PB 锚 1.55/1.94/2.91，对应 fairRange 18.48~34.65 元、中枢 23.10 元、击球区上限 18.48 元，两次运行核心结构一致。


## 2026-12-25：成长股 / 中芯国际类硬科技资本密集型逻辑

- `methodology.json` C7 补充 R7_0（成长股三分类与不线性外推）、R7_6（资本密集型/半导体：capex、折旧、FCF、产能利用率、ASP、正常化盈利与 PB/PS/EV-EBITDA 交叉，FCF 为负不能 PE 单一主锚）、R7_7（研发投入不能当利润，扣非/补助/少数股东权益还原）、R7_8（冯柳含债调整 PE÷ROE 仅辅助）；新增元规则 M9。
- `references/author-methodology-core.md` 与 `author-cases/c7-growth-endgame.md` 增补成长股三分类、立讯 PEG 反例、半导体长/中/短周期与扩产时滞纪律。
- 本地实测 688981 中芯国际：C7 路由；合理区间 44.20~122.60 元（约 2.77x），基准 63.07 元，击球区上限 44.20 元；输出显式使用 capex/FCF（2025 capex 599.5 亿、FCF -398.7 亿）、少数股东权益 33.8%、扣非与归母差异、历史 PB/PS 中位数与 P90，并在乐观情景才使用高增长假设。


## 2026-12-25：修复同业选择（新股/688 行业映射缺 mcap 导致跌到 L2 小盘）

- `industry_peers.peers_for` 不再因为 `industry_map` 中 `mcap/name` 缺失而跳过三级行业同组样本；对缺失市值样本用距离惩罚并允许进入候选，由 `fetch_peers` 取实时行情补齐。
- `get_peer_codes` / `peers_for` 支持传入实时总市值；`batch_runner` 传入 `quote.market_cap`。
- 688981 中芯国际同业从「三佳科技/中晶科技/台基股份/博通集成/阿石创」变为更可比的「赛微电子/华虹宏力/灿芯股份/晶合集成/芯联集成-U」（三级行业 X400105 晶圆制造）。


## 2026-12-25：宇树科技（688836）案例——成长股路由与可复现成长锚

- **路由修复**：C1 的“毛利率历史极值”兜底原先同时匹配区间低端与高端，导致宇树科技（毛利率因产品结构变化处于区间低端、利润/收入高增、PE 500x）被误判为周期价格型。现仅匹配“毛利率历史高位”，且排除“高增长+高PE”成长特征；周期行业关键词仍直接命中 C1。
- **短样本标记**：`valuation_history` 增加 `trading_days/span_days/short_history/note`。宇树科技 2026-08-19 上市，样本仅 86 个交易日，底座明确提示不能把上市以来分位当作长期估值中枢，并写入 gaps。
- **C7 程序化成长情景锚**（`anchors.compute_growth_anchors`）：
  - 基准盈利用 TTM 归母净利（5.6054 亿），不用单季年化；增长证据取“最新累计收入同比 / 公司收入指引中值 / 最近年报收入同比”的中位数（宇树科技：55.71% / 40.52% / 332.64% → 55.71%），不设统一行业增速上限；仅保留 100% 低基数异常保护，同业收入增速中位数（宇树科技同业约 -2.96%）只作行业参照并要求在 cross 解释差异；
  - bear：利润 TTM×0.85，PE 30+0.2g（g=增长证据中位数）；base：利润×[1+(10+0.4g)%]，PE 40+0.4g；bull：利润×[1+(30+0.8g)%]，PE 70+0.8g；
  - 宇树科技（g=55.71）：bear 196.02 亿 / base 461.84 亿 / bull 1121.07 亿，对应 48.46 ~ 277.17 元、中枢 114.19 元、击球区 79.93 元；加入锚前两次运行 C7 曾出现 315 亿/440 亿基准漂移，加入锚后由程序锁定情景骨架，LLM 只负责解释与交叉验证；
  - 若沿用 40% 统一封顶则为 44.76~229.00 元；去掉固定上限后 fairHigh 约 277 元，400 元以上需要 2 年终局/高 PS 假设，不能进入基准情景；
  - 规则与语料一致：高增长不线性外推、TTM 口径、FCF/资本开支/研发口径需在 cross 交叉验证，终局推演只作乐观上限。
- **同业结构化字段**：`apply_peer_fields` 用底座实取行情对齐 `peers.names/pe/pb`，宇树科技从 LLM 只列 2 家变为本股+5 家全量：埃斯顿、江苏北人、埃夫特-U、景业智能、迈赫股份；保留模型撰写的 note/bullets。
- 实测本地 cg2api：单只耗时约 126~129 秒（LLM ~118~119 秒），校验通过；合理区间 48.47~277.18 元，现价约 693 元处极端定价区，结论“好公司≠好股票/不买贵”与作者纪律一致。

## 2026-12-25：按原作者语料补充“反向推导”纪律（寒武纪案例）

- 语料要点（仅提炼原则，不复制原文）：目标市值 ÷ 参考 PE → 所需归母净利 → ÷ 正常化净利率 → 所需营收，再对照公司 TTM 营收、增速、产能、客户/份额评估 2~3 年兑现概率；作者明确称终局推演“全部是靠猜”，只能作乐观情景/概率判断，不能写成事实或进入 base；普通人能看清 2~3 年已很厉害，核心假设应列多空理由并比较权重。
- 落地：
  - `methodology.json` 新增 C7 规则 `R7_9`（强制）；`author-methodology-core.md` 与系统提示词同步加入反向推导、可见性边界、多空权重、估值只是标示工具等纪律；
  - `compute_growth_anchors` 输出 `market_implied`（30/50/70x 参考 PE 下的所需净利/营收/营收倍数）和 `anchor_multiples`（锚对应 TTM PE/PS），并注入 C7 指令，要求 LLM 在 `cross` 评估 2~3 年实现概率并标注“推演/靠猜”；
  - 宇树科技示例（现价约 690 元/市值 2791 亿、TTM 净利率 23.86%）：30/50/70x PE 分别需要净利 93.0/55.8/39.9 亿、对应营收 390/234/167 亿（TTM 营收 16.6/10.0/7.1 倍）；若按 400 元（1618 亿）反推，50x 需净利 32.4 亿/营收 135.6 亿（5.8 倍 TTM 营收），70x 需净利 23.1 亿/营收 96.9 亿（4.1 倍）。这解释了为什么 400 元是“2 年终局概率推演”而非当前基准。

## 2026-12-25：网页改为“现价隐含的要求”并增加落地可行性分析

- 详情页第五部分由“市场现在定价了什么？”改为“现价隐含的要求是什么？”；前端新增 30/50/70x PE 表格（需要归母净利 / 需要营收 / 相当于 TTM 营收倍数），随实时价格联动；无数据或 TTM 亏损时隐藏表格并说明原因。
- 后端新增 `compute_market_implied(raw_data)`：确定性输出 `marketImplied` 结构（`price/marketCap/ttmNetProfit/ttmRevenue/ttmNetMargin/currentPe/currentPs/cases[]/note`），由 `batch_runner` 写入每只股票数据；`format_data_context` 和 C7 指令同步注入，供 LLM 解读。
- LLM 的 `marketPricing` 从“正向/反向逻辑”升级为：先解读现价隐含要求，再结合公司指引、最新增速、分部、产能/客户、行业阶段与同业，分析 2~3 年落地的可行性；不能只做线性外推，必须识别是否存在行业/公司的指数级或非线性变化（新品放量、渗透率跃升、产能释放、大客户突破、政策/技术拐点），并要求引用已披露事实、先行指标、时间窗口和证伪条件，没有证据的写入 gaps。
- 宇树科技实测：现价 690 元、市值 2790.8 亿，TTM 净利率 23.86%，表格为 30/50/70x → 需净利 93.03/55.82/39.87 亿、需营收 389.92/233.95/167.11 亿（16.6/10.0/7.1x）；LLM 结合收入 +55.71%、2026H1 收入指引中值 40.52%、扣非预告下降 6.43%~21.97%、分部毛利率、现金与存货、同行正 PE 中位数等，判断“现价隐含的 2~3 年营收利润要求兑现概率低；非线性放量缺乏订单/客户/产能证据，只能作为待验证推演”。
- 溢价/折价归因（2026-12-25 追加）：`zones` 偏贵区/极端定价必须点名“支撑现价的是预期与流动性，而不是已公开经营数据足以验证的盈利/现金流”，并给出市场给溢价的具体理由；找不到可验证理由则定位为流动性/主题炒作/估值博弈。击球区/偏低区必须写清折价对应的情况和公司具体理由（业绩、毛利率、现金流、负债、治理、周期、摊薄、流动性等）与修复条件；找不到基本面理由则定位为流动性/情绪折价。新增 `premiumDiscount{premium,discount}` 短字段，现价高于 fairHigh 或低于 fairLow 时整合进“一句话结论”并分别标红/标绿；价格在合理区间内不显示。
- 网页精简：击球区卡片只显示“≤ X 元”，隐藏七折说明文字，减少重复信息。

## 2026-12-25：同业选择优化（避免“建筑股/材料股”式微妙错位）

- 问题：原逻辑用三/二级行业 + 概念重叠计数 + 重市值惩罚；概念里“融资融券/深股通/国企改革/一带一路”等噪声标签会盖过产品差异，且只取三级行业会把“立昂微（硅片+功率器件）”全部匹配成半导体材料公司，把“北新路桥”匹配成泛建筑公司。
- 优化：
  - 主营/公司名分词改为 IDF 加权：过滤“工程/施工/业务/租赁”等通用词，按全市场稀有度加权“路桥/公路/高速/收费/硅片/功率/芯片/机器人”等特征词；采用目标覆盖率 + 对称 Dice，避免业务项多的大公司被 Jaccard 误罚；
  - 候选池改为“同三级行业 + 同二级行业内业务覆盖度≥0.15的公司”；概念标签先过滤融资融券/指数/资金面等噪声，再作为低权重辅助；
  - 市值只做轻惩罚（0.15×|log 市值比|），不因市值差距把四川路桥/山东路桥这类真同业挤掉；缺失 mcap/biz 的映射样本给保守距离与缺失惩罚，避免无名小票仅凭概念挤掉五粮液等真同业；
  - 市值下限仍自适应 10%→5%→2%→0，缺失业务信息的样本最后兜底。
- 验证（本地 maps，无网络）：
  - 002307 北新路桥 → 浙江交科、四川路桥、龙建股份、山东路桥、浦东建设（4 家路桥/公路施工 + 1 家市政基建，出现“桥梁股”特征）；
  - 605358 立昂微 → 中晶科技（硅片+功率芯片）、扬杰科技、捷捷微电、上海贝岭、新洁能（不再只有材料股）；
  - 600519 贵州茅台 → 五粮液、山西汾酒、泸州老窖、洋河股份、古井贡酒；
  - 688981 中芯国际仍为华虹宏力/晶合集成/灿芯股份/芯联集成/赛微电子；新增 `tests/test_industry_peers.py` 4 个回归测试，pytest 50 passed。


## 2026-12-29：作者案例驱动重构（Phase 0-3 落地）

- 新增 `valuation_expert/data_profile.py`：**StockProfile**（底座事实/派生指标/覆盖度/缺口）与 `docs/data_dictionary.md`、`data/seed/data_dictionary.json` 字段字典，统一底座字段口径。
- 新增 `valuation_expert/playbooks.py` + `data/seed/playbooks.json`：**Playbook 注册表**（CYCLE_UNIT/CYCLE_PROFIT/CYCLE_PB/DIVIDEND_BOND/CAPACITY_UNIT/HIGH_DEBT/EVENT_TARGET/SOTP/GROWTH_ANCHOR/GROWTH_TERMINAL/CAPITAL_INTENSIVE_PB/BANK_PB/REVERSE_PE/ASSET_FLOOR/GENERAL），集中维护触发条件、required_inputs、公式/情景规则、买点折扣、校验规则与作者案例引用；`method_routing`/`llm_router` 输出增加 `playbook`，规则引擎可自主识别战略稀缺成长终局（不再只依赖 LLM 路由）。
- 新增 `valuation_expert/evidence.py`：**SearchPlan/EvidenceItem/EvidenceBundle** 结构化证据服务（按 Playbook + 个股缺口定向问题、来源/质量分级、推算/代理标注、24h 缓存、短响应重试、结构化证据表渲染）；`search_supplement.py` 改为兼容包装。
- 新增 `valuation_expert/recipes.py`：**确定性 ValuationRecipe**（C1 周期正常化/PB、C4 分红÷国债+100bp 压力与利润PE上限、C7 成长/重资产/终局、C2 含债 PE 指标、C3 五因子/单P 提示等）；`batch_runner` 接入 Recipe caps 并修复 `_prevalidate_fix` 用 LLM 旧 fairRange 覆盖程序锚的问题；`fairRange/levels/zones/buyLine` 由 Recipe 统一校准。
- 修复：C2 有息负债占比按（总负债−合同负债）口径并允许地产开发类（万科案例）；C2 不再误伤消费品牌/净利爆发增长；C4 消费品牌小幅利润下滑仍可走类债锚；`_growth_metrics` 优先使用 `finance.annual` 近 10 年而非 6 期 income；LLM 路由护栏复用 `method_routing.guard_class`；`chat()` 成功重置熔断计数。
- 新增 `scripts/eval_author_cases.py` + `data/seed/author_case_fixtures.json`（19 条作者案例结构化断言），以及 `tests/test_author_case_eval.py`、`tests/test_recipes_evidence.py`。
- 实测本地：600887 伊利 → DIVIDEND_BOND 合理区间 18.86~36.15 元（中枢 29.87，接近作者 28-33 元）；002714 牧原 → CYCLE_PROFIT 21.54~32.31 元（正常化盈利锚 + 数量关系表）；603629 利通电子 → CAPACITY_UNIT（搜索得到 38,000P、单P年化净利 3.34 万元/P）；688256 寒武纪 → GROWTH_TERMINAL（2000~6000 亿终局情景）。
- 版本：`methodology.json` `1.16-playbooks-2026-12-29`。当前改动仍为本地分支，未推送；云端全量任务仍运行在 `fa09990`。

## 2027-01-01：全量体检修复轮（云端 41/300 失败复盘 + 外部审查合并）

- **证据层（evidence.py，schema 5）**：取数前剥离日期/期间/年份；字段量纲白名单（产能只收物理单位、百分比必须带 %、单价必须带“元/单位”）；“未查到/未披露/暂无公开”且无合法数值一律记 unanswered 不生成条目；P/千P→万P、元/P→万元/P/年、/半年·/月年化；“亏损 N 亿”取负；1990–2035 四位整数视为年份不作销量。research 文本拼接损坏检测（重复/重叠行 >25%）：最多重试一次、损坏结果不写缓存、`corrupted` 标记透传给主 LLM；`render_evidence_context` 始终附原文摘要。
- **周期 PB 独立（anchors/recipes）**：`compute_cycle_pb_anchors` 只返回纯 PB 口径（历史分位 / 亏损破净 ≤1.0×PB），中周期正常化盈利锚独立返回；CYCLE_PB Recipe 对两者**逐档取高并注明**（作者牧原 2023 口径）。透镜去重：与主透镜 caps 相同的透镜不再重复列。
- **HIGH_DEBT 回归诊断口径**：作者案例没有给出 EV→权益的确定性换算，删除“利润×真实PE−净负债”自创 caps；含债 EV/真实 PE/偿债年数作为诊断透镜与 KPI（`equity_if_true_pe_10_15` 仅对照），caps 用利润×保守 PE（8/12/16），地产开发一律 reference_only。
- **门禁**：`_sanity_caps`（中枢与现市值/净资产相差 30 倍即丢弃→insufficient）；中枢高于现市值 3 倍不标 reliable；SOTP 只有搜索分部利润与 TTM 净利比值在 0.25~4 内才给 caps（避免飞亚达/双成类空拍）；`_clamp_width` 几何对称压缩（3x → ±1.73x）；CONTRACT_MFG 保留作者 10–15PE（立讯案例为准），FCF<0 且有息负债/市值>35% 时补含债 EV 透镜与风险提示；estimate 级证据只能 reference_only（无买点）；整体估值 playbook 的 `scenarios.main` 不再等比摊分部（消除伪 SOTP）。
- **batch_runner 写入顺序**：Recipe 是 caps 唯一权威——旧锚（周期 PB/成长锚/重资产 PB）只在 Recipe 构建失败时才写；name/shares/market/symbol 由底座程序回填；`ensure_lens_cross_rows` 保证 C1 CYCLE_PB 首锚为 PB 口径、C2 cross 含含债路径。
- **validator 豁免口径**：Recipe 有确定性 caps（reliable/reference_only）或无 caps（占位）时，旧的“按分类拍倍数”硬规则（利润锚失效 PB 封顶、C2 盈利地板、SOTP PB 地板、C7 成长上限、银行 bear PB、首锚名称检查）不再作为硬错误；Recipe 无 caps 走 LLM 自给 caps 时旧规则照常。禁用词“观察线”不再误伤“可观察线索”。
- **买点折扣单一来源**：统一 0.7（`fix_consistency.fix(buy_discount=…)`、`apply_author_buy_levels`、playbook 注册表、prompts、validator 一致）；原分红/银行/通用的 0.9 来自语录层表述，按案例库统一。
- **前端/API/审计**：scan 页新增“参考下沿以下（非买点）”“信息不足”两个灰档与 playbook/状态标签；单股页对 insufficient 显示“信息不足·不参与”、reference_only 显示“仅参考区间”；API `insufficient_anchor` 时 `zoneOfPrice/fairRange/midPoint/buyZone` 为 null；审计按状态分布统计。
- **跑道**：shard 预检 `--llm-rounds 3 --llm-round-wait 45`（网关 ConnectTimeout 不再直接放弃 100 只），步骤超时 4→8 分钟。离线回归脚本 `scripts/regress_pipeline.py`（真实底座 + 伪 LLM 回显 Recipe caps）覆盖 41 只失败股 + 飞亚达 + 深天马。
- 版本：`methodology.json` 待随云端全量重跑更新为 `1.17-fix-round-2027-01-01`。

## 2027-01-01（下午）：通用驱动解构与隐含假设引擎（Blueprint 2027 修订版）

基于外部设计文档 `valuation_refactor_blueprint_2027` 重构，但所有硬规则逐条对照原始语料母本核实：**语料证实的按作者案例硬规则执行；无原文出处的阈值一律标 `origin=system`，不冒充作者铁律**。同时推翻同日上午“买点统一 0.7”的改法——语料直接证明牧原 0.9（53 折扣 10% 为 47–48，L1089）、伊利 0.9（L7535）、北汽 0.7（L7383）、弹性折扣总原则（10%/20%/30% 按竞争力，L8882）。

- **管线**：`pipeline.mode` 默认 `driver_tree`（`legacy` 一键切回上午 Recipe 流程）。流程：底座与公告直连（0 LLM）→ `forensics` 财务体检（0 LLM）→ 同构案例卡（0 LLM）→ `deconstructor` 轻量解构（1 次 low effort）→ `dynamic_evidence` 三级证据（本地公告直提优先，缺关键变量才联网；JSON `quote` 引文核验防幻觉）→ `assumption_auditor` → `formula_engine` 安全 AST 求值与 5 透镜 → 主 LLM 只写推理与多空权重（1 次）→ 程序强写 caps/levels/zones/status。共享网关限流器（`LLMClient` 按 base_url 共享信号量与节流）。
- **买点与单调链解耦（关键契约变更）**：买价 `buyCap = bearCap × safetyDiscount`（0.9 / 0.8 / 0.7），**允许低于合理区间下沿 `fairLow`**。四档边界：`[0, buyZone)` 击球区、`[buyZone, watchLine)` 偏低区（`watchLine = max(buyZone, fairLow)`）、`[watchLine, fairHigh)` 偏贵区、`[fairHigh, +∞)` 极端定价。标签保持 `击球区/偏低区/偏贵区/极端定价` 不变。
- **含债口径**：格力原式 `(市值+总负债−合同负债)÷利润`（未减现金）与万科 `(市值+净负债−现金)÷利润`（有重复扣减歧义）并列展示，不再伪造统一作者公式；高负债风险只在净有息债为正且有实质杠杆压力时触发。
- **资产参考底**：只用有原文出处的算式——商汤 `归母净资产−应收−存货`（不减现金）与双星 `归母净资产−存货`（修正 OCR 空格误读 `9 5亿` 为 95 亿）；不采用自创的固资/票据混合折价系数。
- **跨期假设追踪**：`thesis_tracker.py` 读取线上公开 API 或本地上一版 JSON，对比上期叶节点 base 假设，输出 `thesisReview`（strengthened/on_track/weakened/falsified），并归档 `output/history/{code}.jsonl`。
