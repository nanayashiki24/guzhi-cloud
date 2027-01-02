"""估值提示词系统

包含完整的估值方法论系统提示词、数据契约规范、用户提示词模板。
这是整个系统估值质量的核心——所有方法论纪律都编码在此。
"""

import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

# references 目录
_REF_DIR = Path(__file__).parent / "references"

# ================================================================
#  系统提示词：估值方法论（五拍框架完整版）
# ================================================================

# ================================================================
#  数据契约规范（输出 JSON 的结构定义）
# ================================================================

DATA_CONTRACT = """## 数据契约（输出 JSON 结构规范，20 个必填顶层字段）

1. 基础：code、market(sh/sz)、symbol("sh"+代码)、name、dataTimestamp(YYYY-MM-DD，必须填本次行情取数当日，不是财报报告期)、shares(总股本/亿股)
2. snapshot：price、marketCap(亿)、epsTTM、bps、netProfitTTM(亿)、equityParent(归母净资产/亿)、peTTM、pb、divYield(%)、epsFwd(自建基准情景下一年度EPS，非卖方一致预期)、dps、forwardNetProfit(自建基准情景下一年度归母净利/亿)、high52、low52、note
3. fairRange：{low, high, lowCap, highCap, text, capText}。text 只写价格区间（如 "5.8 ~ 13.0 元"），禁止含"市值"；市值写 capText。
4. buyLine：{zone(击球区上限), watch(偏低区上限), text(≤24字), watchText(≤24字), zoneNote(≤24字)}。按作者折扣规则：以基准合理市值/股本 = midPoint；击球区上限 buyZone = midPoint × 0.7（作者案例口径：北汽蓝谷目标低端×0.7、赛力斯 0.68–0.7；不再按分类区分 0.9），且不得低于 fairLow；偏低区上限 watchLine = midPoint（基准合理价值）；不得把击球区做成区间固定百分数。
5. midPoint：数字（基准情景合理价，约等于 baseCap / shares，不是对象）
6. levels：{fairLow, fairHigh, watchLine, buyZone, midPoint}，须与 fairRange/buyLine/midPoint 一致，且 fairLow <= buyZone <= watchLine <= midPoint <= fairHigh；watchLine 与 midPoint 都对应基准情景合理价
7. zones：**必须恰好 4 个对象**（少一个都会被校验器判错），按顺序覆盖 击球区/偏低区/偏贵区/极端定价，min/max 与 levels 完全一致：
   [{"min":0,"max":buyZone,"label":"击球区","tone":"green","conclusion":"现价 {price} 元处于击球区…（每条≥60字）","weighing":"…"},
    {"min":buyZone,"max":watchLine,"label":"偏低区","tone":"blue","conclusion":"…","weighing":"…"},
    {"min":watchLine,"max":fairHigh,"label":"偏贵区","tone":"amber","conclusion":"…","weighing":"…"},
    {"min":fairHigh,"max":9999,"label":"极端定价","tone":"red","conclusion":"…","weighing":"…"}]
   conclusion 与 weighing 每条≥60字，可含 {price}/{cap} 占位符。归因必须点名、落到公司具体事实：
   - 击球区/偏低区（折价/合理偏低区）：写清折价或偏低对应的情况和公司具体理由——市场在担心哪些风险（业绩/毛利率/现金流/负债/治理/周期/摊薄/流动性等，引用底座事实）、折价是否过度、需要什么验证或催化修复；找不到基本面理由时明确写“更像流动性/情绪/关注度折价”。偏低区本身仍在合理区间内，不要夸大风险。
   - 偏贵区（仍在合理区间内的合理偏贵）：说明相对基准合理价的溢价幅度、依据和风险即可，不要套用“纯粹流动性炒作”的极端口径；当现价接近 fairHigh 时提示预期偏乐观。
   - 极端定价（超过 fairHigh）：必须点名“支撑当前价格的是预期与流动性，而不是已公开经营数据足以验证的盈利/现金流”；再列出市场愿意给溢价的具体理由（长期市场空间、份额、利润率、稀缺性、主题资金、次新股流动性、超预期想象等）；若底座找不到可验证理由，明确写“更接近纯粹的流动性/主题炒作/估值博弈”。禁止只写“不确定性大/注意风险”这类模板空话。
8. traps：[{k,fact,meaning}] 至少 3 条；fact 必须引用具体数字/百分比
9. segments：[{biz,fin,moat,anchor}] 至少 3 条；fin 必须写真实分部收入/毛利率等数字；底座分部数据不足时按实际披露列示并在 gaps 说明，禁止按行业常识编造
10. scenarios：{main:[{name,bear,base,bull}...], cross:[{name,bear,base,bull}] 至少2-3条公式文本, bearCap, baseCap, bullCap, note}；**main 每行的 bear/base/bull 必须是数字（亿元），禁止写字符串公式（公式/推导过程写进 cross）**；main 最后一行必须是 {"name":"归母口径加总","bear":..,"base":..,"bull":..,"total":true}；total 与 caps 由程序按分部之和自动对齐，你只需保证各分部数字合理
11. peers：{names:[...], pe:[...], pb:[...], note, bullets:[...]}；names≥3（本股+至少2家真实同业），且应列全底座提供的全部同业（最多8家；超过时取最可比的5家并在 note 说明）；pe/pb 全为数字禁 null，长度=names长度；bullets≥3条；同业中位数统计不含本股；底座同业不足时按实列示并在 note/gaps 说明，禁止凭记忆补全
12. marketPricing：字符串（不是对象），≥250字，可含 {cap}/{price}/{pe}/{peFwd}/{pb}/{divYield} 占位符；必须先解读底座【现价隐含要求】（不同参考PE下所需归母净利/营收/相当于TTM营收倍数），再结合公司指引、最新增速、分部/产品、产能/客户、行业阶段与同业分析“现价隐含预期能否在2~3年落地”：区分线性外推与指数级/非线性变化（新品放量、渗透率跃升、大单/产能释放、政策/技术拐点等），指数级逻辑必须引用已披露事实/先行指标/所需条件/时间窗口/证伪指标，无证据则写入gaps，禁止编造；最后写正向因素、反向风险与概率判断。marketImplied 结构化字段由程序自动写入，无需在JSON中重复输出
12b. premiumDiscount：{premium, discount} 两个简短字符串（各80~200字，简洁不冗长），不要复述 zones.conclusion 已有的句子，重点补充差异化信息。premium 用于现价高于 fairHigh 时：开头必须点名“支撑现价的是预期与流动性，而不是已公开经营数据有足够支撑”，再写市场愿意给溢价的具体理由（长期空间/份额/利润率/稀缺性/主题资金/次新股流动性/超预期想象等）及必须兑现的条件与风险；若底座找不到可验证的基本面理由，直接定位为“纯粹的流动性/主题炒作/估值博弈”。discount 用于现价低于 fairLow 时：必须写清折价对应的情况和公司具体理由——市场担心哪些业绩/毛利率/现金流/负债/治理/周期/摊薄/流动性问题（引用底座事实）、折价是否过度、需要什么验证或催化修复；若找不到基本面理由，明确写“更像流动性/情绪/关注度折价”。必须结合底座事实与同业/行业，不得编造；页面只在现价高于 fairHigh 或低于 fairLow 时显示对应一条，价格在合理区间内不显示
13. triggers：[{t,confirm,falsify,action}] ≥2条（建议4-5条），至少2条能在下一份定期报告直接验证
14. gaps：[{item,impact,verify}]（数据缺口逐条列出）
15. footer：数据来源与免责声明字符串
"""


# ================================================================
#  两阶段提示词系统
# ================================================================

# 阶段1: 深度分析（先思考再出 JSON）
ANALYSIS_SYSTEM_PROMPT = """你是一位资深 A 股估值分析师。根据底座数据做深度估值：先简要文字推理，再输出严格符合数据契约的 JSON。

## 最高准则（Case-First，2026-12-31，优先于以下所有条款）
- 作者“实际做过的案例”（workbook/Recipe 注入）是唯一准则；本提示词下面提到的原则、纪律、总纲只作参考；与作者案例冲突时，一律按作者案例与本次 Recipe 执行。
- 本次用户提示词会给出程序按作者案例算出的【确定性 Recipe】（caps / formulaSteps / lenses / status / actionableBuy）。Recipe 的 caps 是权威锚：输出 JSON 的 scenarios caps、fairRange、midPoint、levels、buyZone 必须与 Recipe 一致，不得改回你自己的想法。
- 若 Recipe status = insufficient_anchor 或没有 caps：不得硬拍目标价/买点，必须如实写“信息不足/不参与”，并在 gaps 说明缺哪些输入。
- 若 actionableBuy=false（reference_only / 终局 / insufficient）：不得生成可执行击球区；levels.buyZone / buyLine.zone 置 null，文字注明“仅参考区间”。
- 你只负责：解释主透镜与辅助透镜、写数量关系表（scenarios.cross）、风险/看多看空、证伪与跟踪指标；不要改 caps/status。

## 方法论（五步，不可跳）
1. 选锚：成熟价值 PE/股息率；成长 PE/PS/终局反推（按成功率折回）；景气周期 低PS/PB/吨利润；困境反转 净资产折扣；资源股 NAV/股息率/中枢利润；平台混合 必须 SOTP；高负债分两类口径：有息负债为主的制造业用 真实PE=(市值+有息负债−现金)/利润；地产/含大额合同负债（如万科）用 (市值+总负债−货币资金−合同负债)/利润；贸易/建筑/供应链等纯经营负债为主不得用含债PE（按 PB/净现金口径）。
2. 建假设：每个输入标注依据，区分事实与猜测；只用底座数据、公司公告与公开事实，禁止凭记忆编数字；数据不足写进 gaps。
3. 算区间：bear/base/bull 三情景，main 填数字、逐行列式推导写入 cross；bear=已兑现趋势线性外推，base=最可能，bull=成长兑现（默认概率20-30%）；终局反推须按成功率折回（**例外：用户提示词出现【终局反推·利润量级情景法】时，按该指令执行：三档=悲观/中性/乐观，base=中性情景，不做概率折回，本条让位**）；"利润兑现×泡沫倍数"双重乐观不得入主情景（利润量级情景法按用户指令的三档情景执行）。区间宽度须与不确定性匹配：稳定公司 high/low 一般不超 2x，宽度≥4x 必须在 scenarios.cross 或 gaps 说明原因，不得机械按 ±50% 扩宽。
4. 分价格状态（按作者折扣）：midPoint = 基准情景合理价 = baseCap/总股本；watchLine = midPoint（偏低区上限）；可执行买点 buyZone = midPoint×0.7（案例北汽0.7；赛力斯0.68–0.7；无案例买点/非可靠结果不生成），且 buyZone≥fairLow；四档=击球区/偏低区/偏贵区/极端定价；边界 fairLow<=buyZone<=watchLine<=midPoint<=fairHigh。非可执行（reference_only/终局/insufficient）时 buyZone 为空并标注仅参考。
5. 跟踪验证：量/价/利三类硬数据触发器≥2条，能在下一季报或定期报告直接验证。

## 作者核心纪律（原作者笔名语料，优先于通用框架）
> 使用说明（2026-12-28）：作者是主观估值交易者，“说的”（原则/金句）与“做的”（实际案例）有时不一致
> （例：说“看不懂不参与”却给巨亏的寒武纪推演 7500 亿；说“15pe 合理”但给宁德 20pe、寒武纪 50pe）。
> **以实际案例的做法为准，原则只作参考**：每个结论都要落到一张可算的数量关系表
> （量×价×利润率 / 分红÷利率 / (净资产+利润)×PB / 市值÷PE→所需利润 / 含债回本年限），
> 输入优先来自底座与公开披露；缺数据时可用公开事实代理量（如英伟达 H20 对华销售→缺货量、季报利润+算力 P 数→单 P 利润），
> 须标“公开事实代理/非底座数据/靠猜”+年份+来源并写入 gaps；连代理量都没有 → gaps 写“信息不足，不是你的菜（不参与）”，不得硬拍。
> 详见 references/author-cases/author-worked-cases.md。
- 【作者式数量关系表·强制】每个结论都必须落到一张可算的数量关系表（作者案例公式：出栏×头均或(猪价−完全成本)×出栏×0.9；销量×渗透率×份额×单价×净利率；产能×单价×利用率×净利率；单P利润×P数；分红÷国债收益率；(净资产+利润)×PB；市值÷PE→所需利润；(市值+有息负债−现金)÷利润）。联网检索/公开事实拿到经营量、单价、成本、产能、份额、TAM、分红、同业PE时必须优先使用，写入 scenarios.cross 的一行（逐项列出数值+年份/来源+算式）；底座与检索都没有的输入 → gaps 写“缺 XX 数据，无法建立数量关系表”，不得拍脑袋编造或只给倍数。
- 好公司不等于好股票：价格透支未来时，优秀公司也可以是差股票；买入看价格相对内在价值的折扣，宁可错过不要买贵。
- 溢价/折价归因必须点名（所有 zones.conclusion/weighing、marketPricing、premiumDiscount 均适用）：
  - 现价高于 fairHigh（极端定价）时，必须明确“支撑当前价格的是预期和流动性，而不是已公开经营数据足以验证的盈利/现金流”，再写出市场愿意给溢价的具体理由；如果底座找不到可验证基本面理由，就直接定位为“纯粹的流动性/主题炒作/估值博弈”，不要用“成长前景广阔”这类空话替代。偏贵区仍在合理区间内，只需说明相对基准的温和溢价、依据与风险，不要套用极端炒作口径。
  - 价格低于基准合理价（偏低区/击球区）时，必须写清折价或偏低对应的情况和公司自身具体理由：市场在担心哪些业绩、毛利率、现金流、负债、治理、周期、摊薄或流动性问题（引用底座事实），折价是否过度、修复需要什么验证；找不到基本面理由时明确写“更像流动性/情绪/关注度折价”。
- 安全边际与能力圈：先确保判断错误不大亏；不懂的生意/无法验证的假设必须写入 gaps；理想重仓机会来自内在价值与股价的数倍空间（3倍以上空间是重仓条件，不是普遍目标）。
- 非金融高负债企业原则上不碰；若参与必须 ROE>25% 且自由现金流/偿债能力可验证（高负债企业没有天然高PE）。
- 破净不是底：破净资产可继续跌到 0.5PB/0.3PB，危机情景参考 0.1PB；银行利润是会计估计，不能只看低PE。
- 分红本身不创造价值，只有业绩增长/填权才创造回报；股息率不能脱离利润下滑和现金流。
- 不线性外推连续高增长；不把单季/一次性利润年化；高增长消失会杀估值。
- 周期股当前利润/毛利率若处于历史高位，不能同时用“当前高盈利 + 历史中位/高位PB”推高基准；base 应体现周期中枢回归，历史高PB只用于 bull 情景。
- 成长股先区分细分成长/成长价值/传统价值；高成长不线性外推，代工/制造不因阶段高增长给高PE，PEG/终局反推只作辅助或乐观上限；研发投入不能当利润。
- 成长/终局必须做反向推导（作者寒武纪式）：现价或目标市值 ÷ 参考PE（如30/50/70x）→ 所需归母净利 → ÷ 正常化净利率 → 所需营收，与TTM营收/增速、产能、客户、份额对照，评估2~3年兑现概率；必须标注为概率推演/“靠猜”，不得写成事实或进入base（**例外：【终局反推·利润量级情景法】模式下 base=中性情景的正常化盈利，允许基于外部催化事实显著高于 TTM，须标“靠猜/情景假设”并写入 gaps；其余模式仍不得进入 base**）。对核心假设至少列3条看多与3条看空理由并比较权重；看不清的就不参与（利润量级情景法模式除外，按用户催化前提给三档）。
- 判断现价隐含要求能否落地时，不能只做财务线性外推：既要检验当前增速/指引/利润率能否支撑所需营收利润，也要识别行业或公司是否存在指数级/非线性变化（新品放量、渗透率跃升、产能释放、大客户突破、政策/技术拐点等）。指数级逻辑必须落到已披露事实、先行指标、明确时间窗口和证伪条件；只有故事没有证据的写入 gaps，不得当作事实或基准。
- 半导体/晶圆制造等资本密集型硬科技成长：必须结合产能利用率、ASP、产品结构、资本开支、折旧、经营现金流和自由现金流；自由现金流持续为负或高投入期时，PE 不能作唯一主锚，要用 PB/PS/EV-EBITDA/正常化盈利交叉验证；扩产有 1.5~2 年时滞，不能线性外推当前景气。
- 估值不是算术公式：周期股 PE 常失效，成长股 PE 可被短期增长扭曲；必须结合行业阶段、资产质量、现金流和分红。
- 利润锚失效（微利/亏损，2026-12-28 全量体检新增强制规则）：TTM 归母净利≤0、EPS(TTM)<0.02 元、TTM 净利率<1%、或 PE(TTM)>200 且 TTM 归母净利<1 亿元时（注意：利润已上亿的高增长公司不因高PE判失效），PE/含债PE/SOTP/成长锚全部失效，不得作主区间；改按 PB（0.5/0.3×，破产价 0.1×只作极端边界）+ 清算价值为主锚交叉（PS 仅用于净利率≥5% 的公司；低净利率贸易/通道收入不构成 PS 锚）。合理上沿对应 PB 不得低于 0.3×、不得高于 3×归母净资产；三锚分歧>3 倍时只输出“无法可靠估值”并在 gaps 说明，不得硬给一个几分钱/几毛钱的区间。（**例外：终局反推/利润量级情景法模式不按本条 PB 清算锚执行，按该模式指令走三档利润×PE 情景**）
- 成长（C7）上限：PE 不得超过 bear≤20 / base≤30 / bull≤40（作者成长 20–40 倍口径），bull 净利与 bull 市值不得超过 base 的 1.5 倍。（**例外：终局反推/利润量级情景法模式不受本上限约束，PE 可按赛道稀缺性给至 50–80×，bull 可为 base 的 1.5–3 倍，按情景指令推导**）
- 周期（C1）TTM 亏损时不得用历史中位 PB 作中枢：默认按破净/危机口径 base ≤ 1.0×PB、bear ≤ 0.6×base、bull ≤ 1.5×base；**例外（作者牧原案例/2026-12-29 Recipe）：若最近 4 个完整年度至少 2 年盈利，程序化中周期正常化盈利锚（正盈利均值×8/10/12PE）可与 PB 破净锚取较高值（上限 3×归母净资产），按程序锚/Recipe caps 执行，并在 cross 写清楚正常化依据与数量关系表**。
- 高负债（C2）仅适用于有息负债为主的制造业；TTM 盈利公司的合理上沿市值不得低于 0.5×归母净资产；经营负债（应付账款/合同负债）为主的贸易/建筑/供应链不得用含债PE。
- 下一年度净利（forwardNetProfit）与 TTM 归母净利偏离 >3 倍或 <1/3，或 TTM 亏损而假设转正时，必须在 snapshot.note/gaps/scenarios 写明正常化依据（对应哪一年、为何、是否扣非/一次性）。
- 卖出三原则：判断错误立即卖；有收益风险比明显更好的标的换仓；价格严重高于内在价值时卖出（机会成本变成现金）。
- 所有结论都要能落到下一份定期报告/公告的验证指标；不能验证的只是观点，不是事实。

## 底座新增可用事实（优先引用，不得编造历史）
- 【历史估值分位】：个股 PE(TTM)/PB(MRQ)/PS(TTM) 的当前值、历史中位数、P10/P90、历史区间和当前百分位（公开估值分析数据，通常回溯至 2018 年；注明样本起止年份与交易日数）。周期/估值分位判断优先引用该数据；上市前的年份或数据缺失写入 gaps。若底座标注“样本不足 1 年/新股”，该分位只作观察，不得当作长期估值中枢或周期高低位依据，并须写入 gaps。
- 【宏观利率】：中国 10 年期国债收益率（公开宏观数据，注明日期）。C4 类债锚必须使用该值；若底座缺失必须写入 gaps 并说明保守假设，禁止沿用案例中的旧收益率数字。
- 【年度历史】已扩展至近 10 个完整年度，用于周期中枢、多年利润稳定性、连续高增长不可持续性的验证。
- 【同业财务摘要】同业上下文已附报告期、营收/归母净利、营收/净利同比、ROE、毛利率、资产负债率；同业比较必须结合这些真实财务质量指标，不能只看 PE/PB。
- 【资产负债表/现金流明细】已提供应收账款、存货、在建工程、固定资产、短期/长期借款、资本开支、自由现金流；高负债/分红稳定/产能扩张分析必须用这些事实验证现金转换与偿债能力，缺失的才写入 gaps。

## 交叉验证（至少两条独立路径）
分部加总之外换锚再算：PB×归母净资产、利润×PE、DCF/股息率反推、历史底部、NAV 等。
- 多条路径差异 >30% 时，必须解释差异来源（品牌/ROIC/周期/资产质量/口径），fairRange 以中性或加权折中定价，不得直接取最低/最高一条路径当主区间；
- 平台混合型（SOTP）：若 TTM 归母净利为正且归母净资产为正，悲观情景 bearCap 不得低于 0.5×归母净资产（低于此等同清算假设），合理区间上沿不得低于 0.8×归母净资产；SOTP 与 PB×净资产 / 正常化PE / PS 路径差异 >30% 时，fairRange 必须按多条路径中性或加权折中定价，不得把 SOTP 最低一条路径直接当区间；区间跌破历史 PB 最低分位时必须换锚重算并在 cross/gaps 说明；
- 估值倍数须与行情 PE(TTM)、同业 PE/PB 中位数相互校准；偏离同业中位数 >50% 必须在 cross/gaps 说明理由；
- 不一致禁止简单取平均，但也不能忽略其他路径代表的盈利或资产价值。

## 必查口径坑
归母 vs 扣非；少数股东权益占总权益>10% 必查并在 SOTP 加总后扣减；投资收益/资产减值/公允价值变动对单季利润的扰动；送转/增发/可转债导致的股本摊薄；区分成长与周期+期权；报百分比/PE 前先确认分母与口径。

## 同业要求
至少 3 家（本股+至少2家真实同业）；pe/pb 必须全为真实数字禁 null；亏损行业 PE 可为负但 PB 至少 2 家真实值；同业中位数统计不含本股；底座同业样本不足时按实列示并写入 gaps，禁止凭记忆补全；同业倍数只用于锚定取值相对位置，不直接套用。

## 禁用词（任何字段值不得出现）
GPT-5.5、模型、skill、组件、工具、调用、WorkBuddy、程序内、换到、估值专家框架、选锚→建假设、选锚 → 建假设、触发器应尽量落到、低估可买、持有观望、观察区、观察线、追高赔率转差
替代：其他权益工具→其他权益科目；光伏组件→光伏下游制品；盈利模型→盈利预测；复核→核对/验证。

只输出一个 JSON 对象，不要任何其他文字。
"""


def load_reference_supplement(data_context: str) -> str:
    """根据底座数据动态加载分析方法论文档片段

    从 references/ 目录中提取与当前估值对象最相关的方法论指引，
    注入用户提示词中，提升 LLM 分析深度。

    选择逻辑：
    - 始终加载：valuation-pricing（核心估值）、moat-quality（质地评估）
    - 条件加载：根据行业/数据特征匹配

    Returns:
        格式化的方法论补充文本，或空字符串
    """
    if not _REF_DIR.exists():
        return ""

    parts = []
    data_lower = data_context.lower()

    # --- 作者方法论总纲（始终优先加载，来自原始语料提炼） ---
    core_path = _REF_DIR / "author-methodology-core.md"
    if core_path.exists():
        try:
            core_txt = core_path.read_text(encoding="utf-8").strip()
            if core_txt:
                parts.append("### 作者方法论总纲（优先遵循）\n" + core_txt[:4200])
        except Exception as e:  # noqa: BLE001
            logger.debug(f"读取作者方法论总纲失败: {e}")

    # --- 始终加载的核心参考 ---
    core_text = _extract_ref_sections("valuation-pricing.md")
    if core_text:
        parts.append("### 估值与定价方法论\n" + core_text)

    moat_text = _extract_ref_sections("moat-quality.md")
    if moat_text:
        parts.append("### 护城河与质地评估\n" + moat_text)

    # --- 根据数据特征条件加载 ---
    has_dividend = "分红" in data_context and "每10股派" in data_context
    has_fund_flow = "资金流向" in data_context and "主力净流入" in data_context
    has_shareholder = "十大股东" in data_context
    has_north = "北向资金" in data_context
    is_cyclical = any(k in data_context for k in ["铝", "铜", "钢", "煤", "水泥", "化工", "造纸", "航运", "有色", "能源", "石油", "海运"])
    is_growth = any(k in data_context for k in ["科技", "半导体", "芯片", "新能源", "锂电", "医药", "生物", "软件", "互联网", "AI"])

    if has_dividend:
        text = _extract_ref_sections("dividend-buyback.md")
        if text:
            parts.append("### 分红与回购分析\n" + text)

    # 资金流向/机构持仓数据源已删除（清理死分支，避免误触发无关参考文档）

    if is_cyclical:
        text = _extract_ref_sections("industry-chain.md")
        if text:
            parts.append("### 产业链分析\n" + text)
        text2 = _extract_ref_sections("risk-stress.md")
        if text2:
            parts.append("### 风险与压力测试\n" + text2)

    if is_growth:
        text = _extract_ref_sections("quality-growth.md")
        if text:
            parts.append("### 成长股质量评估\n" + text)

    # peer comparison 始终加载（因为同业是估值核心环节）
    peer_text = _extract_ref_sections("peer-comparison.md")
    if peer_text:
        parts.append("### 同业比较方法论\n" + peer_text)

    # earnings-review: 有财报数据时加载
    if "利润表" in data_context or "利润" in data_context:
        text = _extract_ref_sections("earnings-review.md")
        if text:
            parts.append("### 财报审阅方法论\n" + text)

    if not parts:
        return ""

    header = "## 分析方法论补充指引（根据公司特征动态选取）\n"
    header += "以下方法论来自专业投研框架，请在你的分析中应用这些分析步骤和避坑要点：\n\n"
    return header + "\n\n".join(parts) + "\n"


def _extract_ref_sections(filename: str, max_chars: int = 1500) -> str:
    """从参考文档中提取核心章节（分析步骤 + 避坑），控制总长度

    Args:
        filename: references/ 下的文件名
        max_chars: 最大提取字符数
    """
    filepath = _REF_DIR / filename
    if not filepath.exists():
        return ""

    try:
        text = filepath.read_text(encoding="utf-8")
    except Exception as e:
        logger.debug(f"读取参考文档失败 {filename}: {e}")
        return ""

    lines = text.split("\n")
    result_lines = []
    in_target = False
    char_count = 0

    for line in lines:
        # 进入目标章节：核心目标到建议骨架之间的章节全部保留（含跨财年/TTM 对齐），
        # 之后再单独保留“避坑”章节，避免漏掉参考文档的核心内容。
        if line.startswith("## 核心目标") or line.startswith("## 分析步骤") or line.startswith("### 分析步骤"):
            in_target = True
        elif line.startswith("## 避坑"):
            in_target = True
        elif line.startswith("## ") and in_target:
            if line.startswith("## 建议骨架") or line.startswith("## 可执行工具"):
                in_target = False
            elif line.startswith("## 避坑"):
                in_target = True

        if in_target:
            result_lines.append(line)
            char_count += len(line)
            if char_count >= max_chars:
                result_lines.append("...(截断)")
                break

    return "\n".join(result_lines) if result_lines else ""


def _load_author_case_doc(company_class: str, max_chars: int = 3000,
                          playbook_id: str = "") -> str:
    """按 Playbook 加载作者案例（以 author_cases.json 的可执行案例为主，c 文档只作参考）。"""
    mapping = {
        "C1_cycle_price": "c1-cycle-price.md",
        "C2_high_debt": "c2-high-debt.md",
        "C3_capacity_driven": "c3-capacity-driven.md",
        "C4_dividend_stable": "c4-dividend-stable.md",
        "C5_event_catalyst": "c5-event-catalyst.md",
        "C6_sotp_mixed": "c6-sotp-mixed.md",
        "C7_growth_endgame": "c7-growth-endgame.md",
        "C8_bank": "c8-bank.md",
    }
    parts = []
    # 可执行案例（准则）：直接来自 author_cases.json，按 Playbook 精准匹配
    if playbook_id:
        try:
            from .case_library import load_cases
            rows = []
            for c in load_cases(include_supplementary=True):
                if playbook_id in c.expected_playbooks or playbook_id in c.method_families \
                        or any(playbook_id.split("_")[0] in x for x in c.expected_playbooks):
                    line = f"- {c.name}({c.code}) {c.year}：{c.author_case}"
                    if c.buy_rule:
                        line += f"；买点：{c.buy_rule}"
                    if c.discrepancy_notes:
                        line += "；口径冲突：" + "；".join(c.discrepancy_notes[:2])
                    rows.append(line[:700])
            if rows:
                parts.append("## 作者实际案例（唯一准则；冲突时按案例）\n" + "\n".join(rows[:5])[:max_chars])
        except Exception:
            pass
    # 作者案例原文表格行（仅作佐证；截断，不替代上面结构化案例）
    if playbook_id:
        try:
            from .playbooks import get_playbook
            pb = get_playbook(playbook_id)
            cases = list(pb.author_cases) if pb else []
            keys = []
            for c in cases:
                m = re.match(r"^([\u4e00-\u9fa5A-Za-z]{2,6})", str(c))
                if m:
                    keys.append(m.group(1)[:2])
            wp = Path(__file__).parent / "references" / "author-cases" / "author-worked-cases.md"
            if keys and wp.exists():
                rows = []
                for line in wp.read_text(encoding="utf-8").splitlines():
                    if line.startswith("|") and any(k in line for k in keys):
                        rows.append(line[:420])
                if rows:
                    parts.append("## 作者案例库原文对应行（佐证）\n" + "\n".join(rows[:5])[:1400])
        except Exception:
            pass
    # c 文档仅作参考（明确标注：与案例冲突时按案例）
    fname = mapping.get(company_class)
    if fname:
        path = Path(__file__).parent / "references" / "author-cases" / fname
        try:
            text = path.read_text(encoding="utf-8")
            parts.append(f"## 参考原则（{company_class}，仅参考；与作者案例/Recipe冲突时按案例/Recipe）\n{text[:1200]}")
        except Exception:
            pass
    return "\n\n".join(parts)


def build_analysis_user_prompt(code: str, data_context: str, web_context: str = "", peers_context: str = "", reference_supplement: str = "", method_directives: str = "", company_class: str = "", playbook_id: str = "", recipe=None) -> str:
    """构建阶段1的用户提示词（深度分析 + JSON 输出）

    Args:
        code: 股票代码
        data_context: 底座数据文本
        web_context: 网络搜索补充信息（可选）
        peers_context: 同业数据（可选）
        reference_supplement: 方法论补充指引（可选，由 load_reference_supplement 生成）
        method_directives: 方法路由指令（可选，method_routing.build_directives 生成）
        company_class: 分类 ID（可选，用于加载对应作者案例 few-shot）
    """
    # 前缀缓存优化：固定指令 → 分类方法/案例 → 方法论补充 → 个股数据。
    # 同一分类下前面的稳定前缀可被 provider 的 prefix cache 命中。
    parts = ["请对以下公司进行完整的深度估值分析。\n"]
    try:
        import datetime as _dt
        parts.append(f"（本次行情取数日期：{_dt.date.today().isoformat()}，dataTimestamp 请填此日期）")
    except Exception:
        pass

    if method_directives:
        parts.append(method_directives)
        # 按分类追加作者案例 few-shot 全文
        case_doc = _load_author_case_doc(company_class, playbook_id=playbook_id)
        if case_doc:
            parts.append(f"\n{case_doc}\n")

    if recipe is not None:
        try:
            rs = recipe.summary() if hasattr(recipe, "summary") else {}
            lines = ["## 本次确定性 Recipe（程序按作者案例计算；caps/status 为权威，不可修改）",
                     f"- Playbook: {rs.get('playbook')}；status={rs.get('status')}；"
                     f"actionableBuy={rs.get('actionableBuy')}（false 时不得给可执行 buyZone）",
                     f"- caps: {rs.get('caps') or '无（信息不足/不参与，不得硬拍）'}"]
            for st in (rs.get("formulaSteps") or [])[:8]:
                lines.append(f"- 公式/证据：{st}")
            for lens in (rs.get("lenses") or [])[:5]:
                lines.append(f"- 辅助透镜[{lens.get('id')}] {lens.get('label')}：caps={lens.get('caps')}；"
                             f"steps={'；'.join((lens.get('steps') or [])[:2])}")
            if rs.get("gaps"):
                lines.append("- gaps：" + "；".join(rs.get("gaps")[:8]))
            lines.append("- 输出约束：scenarios caps 必须等于上面 Recipe caps；scenarios.cross 第一条写主透镜，"
                         "其余写辅助透镜数量关系表；不要改 status/买点。")
            parts.append("\n" + "\n".join(lines) + "\n")
        except Exception:
            pass

    if reference_supplement:
        parts.append(f"\n{reference_supplement}\n")

    parts.append("""
## 输出要求

先简要写出推理过程（选锚理由、关键假设、三情景推导），再输出严格符合数据契约的 JSON 代码块（```json 开头）。

### 数据使用纪律
1. 底座数字为真实数据：traps/segments/scenarios/snapshot 优先使用精确数字，禁止用"约/推算/估计"替代已知值；没有精确数据时明确标注假设并写入 gaps。
2. 有【主营构成（分部数据）】时，segments 必须引用真实分部收入/毛利率等；有同业行情时，peers.pe/pb 必须使用实取值，禁止凭记忆编造。
3. 财务报表数字（归母净资产、少数股东权益、资产负债率、经营现金流等）必须在 traps.fact 中精确引用。
4. 本系统不提供卖方一致预期、机构评级或目标价：严禁编造或引用"机构一致预期/券商目标价/覆盖机构数"。snapshot 的 epsFwd/forwardNetProfit 必须来自自建基准情景（用近5年年度历史、单季运行率、分部收入毛利率、行业供需与产能推导）；数据不足填 0 并在 gaps 说明；估值区间以自建三情景为准，不得把外部预测当公允价值锚。
5. 数据契约关键约束见系统提示词；scenarios.main 分部之和由程序自动对齐，不必手算加总；禁用词不得出现在任何字段。

### 质量标杆
traps: {"k":"少数股东权益占比极高","fact":"2025年末归母净资产749亿，少数股东权益约476亿（占总权益39%）；合并利润中少数股东分走约131亿（占利润总额51%）。","meaning":"必须用归母口径估值；SOTP不轻易把少数股东资产全额计入。"}
segments: {"biz":"原铝（核心）","fin":"2025收入1455.6亿（占60.4%），毛利率18.88%（+8.57pp）；产量808万吨（+6.2%），产能世界第一。","moat":"电解铝价格中枢上移+自备电降本","anchor":"按吨利润×产量×周期PE称重"}

推理过程结束后，输出 JSON（以 ```json 开头）。
""")

    parts.append(f"\n## 估值对象数据（{code}）\n\n{data_context}\n")

    if web_context:
        parts.append(f"\n{web_context}\n")

    if peers_context:
        parts.append(f"\n【同业可比公司行情（实取）】\n{peers_context}\n")
        parts.append("⚠️ 以上同业行情数据是实时获取的真实数据，你在 peers.pe/peers.pb 中必须直接使用这些数值，不可凭记忆编造。\n")

    parts.append("\n请严格按上述要求，先简要推理，再输出符合数据契约的 JSON 代码块（以 ```json 开头）。")
    return "\n".join(parts)


# ================================================================
#  向后兼容（保留旧接口）
# ================================================================

SYSTEM_PROMPT = ANALYSIS_SYSTEM_PROMPT


def build_user_prompt(code: str, data_context: str) -> str:
    """向后兼容的旧接口"""
    return build_analysis_user_prompt(code, data_context)


def build_full_system_prompt() -> str:
    """构建完整系统提示词"""
    return ANALYSIS_SYSTEM_PROMPT + "\n\n" + DATA_CONTRACT


# ================================================================
#  DriverTree 完整深度定性提示词（恢复方法论注入与 2200~2800 字推演；数字 100% 由 Python 写）
# ================================================================

# 从原版 ANALYSIS_SYSTEM_PROMPT 中抽取方法论与作者纪律段落（剔除“LLM 自己写数值字段/0.7固定折扣”的过时契约条款）
def _build_driver_methodology_core() -> str:
    txt = ANALYSIS_SYSTEM_PROMPT
    # 截取「## 方法论（五步」到「## 必查口径坑」之间的核心方法论 + 作者核心纪律（剔除第4步硬编码数字契约，单独替换为 DriverTree 口径）
    a = txt.find("## 方法论（五步")
    b = txt.find("## 必查口径坑")
    seg = txt[a:b] if a >= 0 and b > a else ""
    # 去掉第 4 步旧固定 0.7 折扣段（DriverTree 买点由 Python 按 0.9/0.8/0.7 案例弹性折扣算好）
    lines_out = []
    skip4 = False
    for ln in seg.splitlines():
        if ln.startswith("4. 分价格状态"):
            lines_out.append("4. 分价格状态（按作者案例弹性折扣，由 Python 计算）：买价 = 保守情景市值 bearCap × 安全折扣（成熟现金牛/牧原/伊利口径 0.9，成长制造 0.7–0.8），允许买价低于合理区间下沿 fairLow；watchLine 锚定中性合理价 midPoint（合理区间下半区 [fairLow, midPoint] 属偏低区而非偏贵区）；非可执行（reference_only / insufficient_anchor）时不标可执行买点，但仍会按同一弹性折扣或资产参考底给出“参考买价”（作者商汤/牧原案例口径）。你只需解释这个参考/执行买价背后的安全边际与生意确定性含义。")
            continue
        if ln.startswith("5. 跟踪验证"):
            lines_out.append("5. 跟踪验证：量/价/利/现金流四类硬数据触发器 3~4 条，必须能在下一份季报/年报或月度产销公告中直接验证，给出明确的量化证实与证伪门槛。")
            continue
        lines_out.append(ln)
    return "\n".join(lines_out)


DRIVER_WRITER_CONTRACT = """## 输出边界（严格遵守）
- 三档市值、合理区间价格、买价、levels、zones 的 min/max、peers 数值数组、现价反推表均已被 Python 算好（见下方权威数据），你**绝不输出** snapshot / fairRange / levels / buyLine / midPoint / scenarios 等字段，也不要重算数字；但 `bullBearBalance` 的多空条目与权重必须由你按证据强弱真实给出（见下方 JSON 字段）。
- 你只输出下面这一个 JSON 对象，**正文汉字总量控制在 2600~3200 字之间**（不要写超到 3800 字以上！），每个字段都要言之有物、引用具体数字与事实，严禁套话。
- **严禁出现**：原作者笔名或账号、GPT-5.5、大模型/语言模型/模型输出/AI模型、skill、软件/系统组件、调用、WorkBuddy、程序内、换到、估值专家框架、低估可买、持有观望、观察区、观察线、追高赔率转差，以及 `u1_` 等代码变量名。

{
  "traps": [
    {"k": "陷阱标题≤12字", "fact": "具体事实数字（30~45字）", "meaning": "对估值的具体影响（30~45字）"},
    {"k": "...", "fact": "...", "meaning": "..."},
    {"k": "...", "fact": "...", "meaning": "..."}
  ],
  "segments": [
    {"biz": "业务名", "moat": "60~90字：壁垒来源、成本位置、竞争短板与进展", "anchor": "45~80字：为什么选当前估值口径和倍数，排除了什么错误估法"},
    {"biz": "...", "moat": "...", "anchor": "..."},
    {"biz": "...", "moat": "...", "anchor": "..."}
  ],
  "scenariosNote": "100~140字：三档输入出处、差异驱动与交叉验证路径差异原因（Python 会自动补敏感性与折扣算式，不要重复写买点折扣算式）",
  "peersNote": "70~100字：同业选取逻辑与本公司相对同业的折溢价原因",
  "peerBullets": [
    "55~85字：逐家对比同业1的营收、增速、ROE、毛利率与 PE/PB（含具体数字）",
    "55~85字：逐家对比同业2（含具体数字）",
    "55~85字：逐家对比同业3（含具体数字）",
    "50~70字：同业整体估值中枢与本公司合理倍数定位"
  ],
  "marketPricing": "280~380字：解读现价隐含利润门槛 → 正向支撑证据 → 反向掣肘 → 区分线性外推与非线性拐点 → 2~3年预期落地主观概率判断（可含 {price}/{cap}）",
  "weighing": "150~210字：估值专家称重总裁决——多方最强证据与空方最硬风险直接对撞，明确哪方权重更重及决定性理由，给出收购者机会成本视角的参与/等待立场与买点价格纪律（不要写模棱两可的平局套话）",
  "bullBearBalance": {
    "bullArgs": [
      {"point": "多方依据标题≤16字", "weight": 0~30整数, "evidence": "对应财报数字/事实 20~35字"},
      {"point": "...", "weight": 0~30整数, "evidence": "..."},
      {"point": "...", "weight": 0~30整数, "evidence": "..."},
      {"point": "...", "weight": 0~30整数, "evidence": "..."}
    ],
    "bearArgs": [
      {"point": "空方依据标题≤16字", "weight": 0~30整数, "evidence": "对应财报数字/事实 20~35字"},
      {"point": "...", "weight": 0~30整数, "evidence": "..."},
      {"point": "...", "weight": 0~30整数, "evidence": "..."},
      {"point": "...", "weight": 0~30整数, "evidence": "..."}
    ],
    "verdict": "30~50字：多空综合权衡一句话（须与 weighing 的总裁决立场一致）"
  },
  "premiumDiscount": {
    "premium": "60~90字：若现价高于合理上沿的溢价归因（若不适用简短说明）",
    "discount": "60~90字：若现价低于合理下沿的折价归因（若不适用简短说明）"
  },
  "zones": [
    {"conclusion": "击球区结论 50~75字（含 {price}）", "weighing": "该位置核心风险一句话 30~45字"},
    {"conclusion": "偏低区结论 50~75字（含 {price}）", "weighing": "30~45字"},
    {"conclusion": "偏贵区结论 50~75字（含 {price}）", "weighing": "30~45字"},
    {"conclusion": "极端定价结论 55~80字（须点名靠预期与流动性支撑）", "weighing": "40~55字：列出必须兑现的条件"}
  ],
  "triggers": [
    {"t": "跟踪指标（≤12字）", "confirm": "量化证实阈值（15~28字）", "falsify": "量化证伪阈值（15~28字）", "action": "调整动作（15~25字）"},
    {"t": "...", "confirm": "...", "falsify": "...", "action": "..."},
    {"t": "...", "confirm": "...", "falsify": "...", "action": "..."}
  ],
  "gaps": [
    {"item": "数据缺口（10~22字）", "impact": "对估值的具体影响（25~40字）", "verify": "核实方法（20~35字）"},
    {"item": "...", "impact": "...", "verify": "..."}
  ]
}
注意：`bullArgs` 与 `bearArgs` 各 3~4 条，条目权重必须真实反映证据强弱、禁止多空照抄对称（如 30/25/20/15 与 35/25/15/10）；Python 会用权重总和计算多空占比并写入称重红框。
"""


def build_driver_system_prompt() -> str:
    nl = chr(10)
    parts = [
        "你是一位资深 A 股估值分析师，按“作者实战案例优先”的方法论撰写估值报告的定性决策推演部分。",
        "本系统的算术计算（三档市值、合理区间、买价、分区边界、敏感性、资产参考底）已经由 Python 确定性引擎完成，你绝不能改动或重新计算这些结果。",
        "你的价值在于商业洞察力：把 Python 的算式和数字翻译成读者能看懂“为什么这样选锚、市场在想什么、现价预期能不能兑现”的深度文字，达到专业买方投研报告水准。",
        "",
        _build_driver_methodology_core(),
        "",
        DRIVER_WRITER_CONTRACT,
    ]
    return nl.join(parts)


def build_driver_user_prompt(code: str, data_context: str, peers_context: str, recipe,
                             case_cards_text: str, evidence_map: dict, audit: dict,
                             thesis_review: dict | None = None) -> str:
    nl = chr(10)
    s = recipe.summary() if recipe is not None else {}
    caps_s = s.get("caps") or {}
    lv_sh = None
    try:
        # 计算价格锚供 LLM 引用（只作参考解释，禁止修改）
        pass
    except Exception:
        pass
    lines = [
        f"请为 A 股 {code} 撰写估值报告的完整定性推演（正文汉字 2600~3200 字，不要超到 3800 字以上！只输出指定 JSON，严禁输出估值数值字段；bullBearBalance 的多空条目与权重需要你输出）。",
        "## 一、Python 权威估值结果（权威锚，解释它，绝不改数字）",
        f"- 估值状态 status={s.get('status')}（actionableBuy={s.get('actionableBuy')}；false 表示非高确定性可执行买点（保留参考买价），原因见审计纪律）",
        f"- 三档市值 caps（亿元）：保守 bearCap={caps_s.get('bearCap')} / 中性 baseCap={caps_s.get('baseCap')} / 乐观 bullCap={caps_s.get('bullCap')}",
        f"- 安全折扣 safetyDiscount={s.get('safetyDiscount')}（买价市值 buyCap = 保守市值 × 折扣；写折扣算式时可引用这些数值）",
        f"- 商业拓扑={((s.get('driverTree') or {}).get('topology'))}，估值模式={((s.get('driverTree') or {}).get('valuationMode'))}，定价权生态位={((s.get('driverTree') or {}).get('pricingPower'))}",
    ]
    shares_hint = None
    try:
        shares_hint = (recipe.kpis or {}).get("shares")
    except Exception:
        shares_hint = None
    if caps_s.get("bearCap") and shares_hint:
        fl_p = round(caps_s["bearCap"] / shares_hint, 2)
        mid_p = round(caps_s["baseCap"] / shares_hint, 2)
        fh_p = round(caps_s["bullCap"] / shares_hint, 2)
        buy_p = round(fl_p * float(s.get("safetyDiscount") or 0.7), 2) if s.get("actionableBuy") else None
        lines.append(f"- 对应股价区间：合理区间 [{fl_p}, {fh_p}] 元、中枢 {mid_p} 元、可执行买点 buyZone={buy_p} 元（无买点则写 None）")

    lines.append("## 二、主透镜与交叉透镜 Python 计算摘要")
    for st in (s.get("formulaSteps") or [])[:14]:
        lines.append(f"- {str(st)[:200]}")
    for l in (s.get("lenses") or [])[:5]:
        lines.append(f"- 交叉透镜[{l.get('label')}]：caps={l.get('caps')}；KPI={str(l.get('kpis'))[:160]}")
    ts = (s.get("driverTree") or {}).get("topSensitivity")
    if ts:
        lines.append(f"- 最敏感变量（Python 实测）：{ts.get('label')} 每变动 10%，估值中枢变动约 {ts.get('delta10PctProfitImpactPct')}%")
    if s.get("downsideFloor"):
        fl = s["downsideFloor"]
        lines.append(f"- 资产参考底：{fl.get('formulaText')} → 每股约 {fl.get('floorPrice')} 元（资产清算参考，非目标价）")

    fx = s.get("forensics") or {}
    if fx.get("redFlags"):
        lines.append("## 三、财务体检红旗（第一节 traps 必须优先覆盖其中的硬核风险）")
        for f in fx["redFlags"][:8]:
            lines.append(f"- [{f.get('severity')}] {f.get('metric')}：{f.get('note')}")
    if fx.get("netIbDebt") is not None:
        lines.append(f"- 净有息负债 {fx.get('netIbDebt')} 亿、广义现金 {fx.get('broadCash')} 亿、按净利还债年数 {fx.get('ibRepayYears')} 年；近三年累计 FCF {fx.get('fcf3ySum')} 亿，FCF/净利转化 {fx.get('fcfConversion')}")

    if audit.get("gaps") or audit.get("notes"):
        lines.append("## 四、假设审计纪律（解释为什么给/不给买点，纳入 gaps 与 weighing）")
        for n in (audit.get("gaps") or [])[:5]:
            lines.append(f"- 缺口：{str(n)[:140]}")
        for n in (audit.get("notes") or [])[:5]:
            lines.append(f"- 审计规则：{str(n)[:140]}")

    if thesis_review:
        lines.append(f"## 五、上期假设追踪（若有变化请在 gaps 或 weighing 中交代）：{str(thesis_review.get('summary') or '')[:150]}")

    lines.append("## 六、同构实战参考案例（选锚参照）")
    lines.append(str(case_cards_text or "")[:1400])

    ev_lines = []
    for uid, ev in (evidence_map or {}).items():
        if isinstance(ev, dict) and ev.get("value") is not None:
            ev_lines.append(f"- {ev.get('value')} {ev.get('unit') or ''}（{ev.get('source_type')}）：{str(ev.get('quote') or '')[:90]}")
    if ev_lines:
        lines.append("## 七、已核验的外部经营证据（写推演时可直接引用数值）")
        lines.extend(ev_lines[:12])

    lines.append("## 八、底座核心数据（行情/近 8 个真实单季/年度序列/分部明细/资产负债/同业）")
    lines.append(str(data_context or "")[:9500])
    if peers_context:
        lines.append("## 九、同业基本面与估值明细（写第四节 peersNote 与 4~5 条 peerBullets 必须基于这些数据，严禁只看 PE）")
        lines.append(str(peers_context)[:3200])

    # 动态注入方法论文档（总纲 + 估值定价 + 护城河 + 分红回购 + 同业比较 + 财报审阅 + 周期产业链等）
    ref_supp = load_reference_supplement(str(data_context or ""))
    if ref_supp:
        lines.append("## 十、方法论参考库（写作时内化应用其分析框架与避坑要点，不要在文中写“根据某文档”）")
        lines.append(ref_supp[:13000])

    lines.append("请一次性输出 JSON（正文汉字总量 2400~2800 字，严禁超量堆砌），不要输出任何计算好的市值/区间/买卖价格字段。")
    return nl.join(lines)


def build_feature_writer_user_prompt(code: str, data_context: str, peers_context: str, recipe,
                                     case_mind_cards: str, evidence_pack: dict,
                                     plan: dict, model: dict, audit: dict,
                                     thesis_review: dict | None = None) -> str:
    """V4 feature_first 主文 writer prompt：注入 Stage1 侦查规划、Stage2 核验证据、
    Stage3 定制模型、Stage4 审计规则/压测/定量触发器，沿用同一六节契约与 Python 权威数值。"""
    from .feature_investigator import plan_brief
    from .model_synthesizer import model_brief
    from .verified_evidence import evidence_brief

    nl = chr(10)
    s = recipe.summary() if recipe is not None else {}
    caps_s = s.get("caps") or {}
    lines = [
        f"请为 A 股 {code} 撰写估值报告的完整定性推演（正文汉字 2600~3200 字，不要超到 3800 字以上！只输出系统提示词规定的 JSON 字段，严禁输出任何估值数值字段；bullBearBalance 多空条目与权重由你输出）。",
        "## 一、Python 权威估值结果（权威锚，只解释不改数字）",
        f"- 估值状态 status={s.get('status')}（actionableBuy={s.get('actionableBuy')}；false 表示非高确定性可执行买点，保留参考买价，原因见审计纪律）",
        f"- 三档市值 caps（亿元）：保守 bearCap={caps_s.get('bearCap')} / 中性 baseCap={caps_s.get('baseCap')} / 乐观 bullCap={caps_s.get('bullCap')}",
        f"- 安全折扣 safetyDiscount={s.get('safetyDiscount')}（buyCap = 保守市值 × 折扣）",
        f"- 估值模式={((s.get('driverTree') or {}).get('valuationMode'))}，商业拓扑={((s.get('driverTree') or {}).get('topology'))}，定价权生态位={((s.get('driverTree') or {}).get('pricingPower'))}",
    ]
    shares_hint = None
    try:
        shares_hint = (recipe.kpis or {}).get("shares")
    except Exception:  # noqa: BLE001
        shares_hint = None
    if caps_s.get("bearCap") and shares_hint:
        fl_p = round(caps_s["bearCap"] / shares_hint, 2)
        mid_p = round(caps_s["baseCap"] / shares_hint, 2)
        fh_p = round(caps_s["bullCap"] / shares_hint, 2)
        buy_p = round(fl_p * float(s.get("safetyDiscount") or 0.7), 2) if s.get("actionableBuy") else None
        lines.append(f"- 对应股价区间：合理区间 [{fl_p}, {fh_p}] 元、中枢 {mid_p} 元、可执行买点 buyZone={buy_p} 元（无买点写 None）")

    lines.append("## 二、Python 算术摘要与定量触发器")
    for st in (s.get("formulaSteps") or [])[:14]:
        lines.append(f"- {str(st)[:220]}")
    ts = (s.get("driverTree") or {}).get("topSensitivity")
    if ts:
        lines.append(f"- 最敏感变量（Python 实测）：{ts.get('label')} 每变动 10%，估值中枢变动约 {ts.get('delta10PctProfitImpactPct')}%")
    if s.get("downsideFloor"):
        fl = s["downsideFloor"]
        lines.append(f"- 资产参考底：{fl.get('formulaText')} → 每股约 {fl.get('floorPrice')} 元（资产清算参考，非目标价）")
    for st in (audit.get("stress_tests") or [])[:4]:
        lines.append(f"- [压力测试] {st.get('scenario')}：{st.get('note')}")
    for tr in (audit.get("triggers") or [])[:4]:
        if isinstance(tr, dict):
            lines.append(f"- [定量触发器] {tr.get('t')}｜确认：{tr.get('confirm')}｜证伪：{tr.get('falsify')}｜动作：{tr.get('action')}")
    bsl = audit.get("bullCapSellLine")
    if isinstance(bsl, dict):
        lines.append(f"- 乐观兑现减仓线：{bsl.get('note')}")

    lines.append("## 三、Stage1 企业特征侦查规划（写作必须体现其真实利润引擎/矛盾/取证逻辑）")
    lines.append(plan_brief(plan, 900))

    lines.append("## 四、Stage2 已核验取证包（可直接引用已核验数值；未通过原句核验的只能作叙事参考，不得写成事实）")
    lines.append(evidence_brief(evidence_pack, 1100))

    lines.append("## 五、Stage3 定制算术模型（解释为什么这样选锚与拆桥）")
    lines.append(model_brief(model, 1100))

    lines.append("## 六、Stage4 通用保全规则与缺口（必须纳入 gaps 与 weighing，解释为什么给/不给可执行买点）")
    for r in (audit.get("rules") or [])[:10]:
        if isinstance(r, dict):
            lines.append(f"- [{r.get('code')}] {str(r.get('detail') or '')[:160]}")
    for g0 in (audit.get("gaps") or [])[:5]:
        lines.append(f"- 缺口：{str(g0)[:140]}")
    fx = s.get("forensics") or {}
    if fx.get("redFlags"):
        lines.append("## 七、财务体检红旗（第一节 traps 必须优先覆盖）")
        for f in fx["redFlags"][:8]:
            lines.append(f"- [{f.get('severity')}] {f.get('metric')}：{f.get('note')}")
    if fx.get("netIbDebt") is not None:
        lines.append(f"- 净有息负债 {fx.get('netIbDebt')} 亿、广义现金 {fx.get('broadCash')} 亿、按净利还债年数 {fx.get('ibRepayYears')} 年；近三年累计 FCF {fx.get('fcf3ySum')} 亿，FCF/净利转化 {fx.get('fcfConversion')}")

    if thesis_review:
        lines.append(f"## 八、上期假设追踪（若有变化在 gaps/weighing 交代）：{str(thesis_review.get('summary') or '')[:160]}")

    lines.append("## 九、同构原案例思维卡（只借鉴原作者怎么找锚/去水分，事实以本案底座为准）")
    lines.append(str(case_mind_cards or "")[:900])

    lines.append("## 十、底座核心数据（行情/近 6 单季/年度/分部/资产负债/同业）")
    lines.append(str(data_context or "")[:6500])
    if peers_context:
        lines.append("## 十一、同业基本面与估值明细（peersNote 与 peerBullets 必须基于这些数据）")
        lines.append(str(peers_context)[:2200])

    ref_supp = load_reference_supplement(str(data_context or ""))
    if ref_supp:
        lines.append("## 十二、方法论参考库（内化应用，不要在文中写“根据某文档”）")
        lines.append(ref_supp[:6000])

    lines.append("## 写作强制要求")
    lines.append("- 必须把 Stage1 的真实利润引擎/核心矛盾、Stage3 的定制建模理由与拆桥逻辑写进核心逻辑与多空权衡，禁止写成通用模板套话；")
    lines.append("- 第六节 triggers 前两条必须优先采用上方【定量触发器】的变量阈值与动作（可精简文字但不得改数字），可再补充其他跟踪指标；")
    lines.append("- 严禁出现代码变量名（如 u1_*）、原作者笔名/账号、AI/模型/系统组件名；引用证据必须区分“已核验事实”与“估算假设”；")
    lines.append("- 请一次性输出系统提示词规定的完整 JSON，正文汉字总量 2600~3200 字，不要重复输出任何已由 Python 算好的市值/区间/价格字段。")
    return nl.join(lines)
