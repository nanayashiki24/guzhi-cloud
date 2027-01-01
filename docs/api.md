# 静态 JSON API（公开，但地址前缀不写入仓库）

> 安全说明：JSON API 正常公开部署，但实际路径前缀由 `GUZHI_API_PREFIX`（GitHub Secret / 本地 env）控制，
> 仓库、文档和页面源码里都不保存真实前缀。完整地址只私下提供给需要的调用方；
> 未配置 `GUZHI_API_PREFIX` 时本地部署会跳过 API 上传。

## 端点

以下路径中的 `<prefix>` = 私下的 `GUZHI_API_PREFIX`：

| 端点 | 说明 |
|---|---|
| `GET /<prefix>/v1/guzhi.json` | 全部标的最新估值摘要（`items` 以股票代码为键） |
| `GET /<prefix>/v1/stocks/{code}.json` | 单只标的完整估值详情（与 `guzhi.html?stock=code` 同源） |
| `GET /<prefix>/v1/schema.json` | 字段说明与版本 |
| `GET /<prefix>/guzhi.json` | 兼容路径，与 `v1/guzhi.json` 内容一致 |

旧 `/api/*` 路径已停用（不返回 JSON）。公开 API 支持 CORS。

## `/<prefix>/v1/guzhi.json` 结构

```json
{
  "schemaVersion": "1.0",
  "generatedAt": "2026-12-22 15:30:00",
  "dataAsOf": "2026-12-22",
  "oldestDataTimestamp": "2026-12-22",
  "count": 1557,
  "source": "guzhi-expert",
  "zoneOrder": ["击球区", "偏低区", "偏贵区", "极端定价"],
  "items": {
    "605358": {
      "code": "605358",
      "name": "立昂微",
      "market": "sh",
      "price": 28.14,
      "marketCap": 217.3,
      "peTTM": 155.58,
      "pb": 2.02,
      "divYield": 0.53,
      "fairRange": [12.3, 44.0],
      "midPoint": 23.3,
      "buyZone": 16.3,
      "actionableBuyZone": 16.3,
      "buyZoneType": "actionable",
      "watchLine": 23.3,
      "zones": {
        "击球区": [0, 16.3],
        "偏低区": [16.3, 23.3],
        "偏贵区": [23.3, 44.0],
        "极端定价": [44.0, 9999]
      },
      "zoneOfPrice": "偏贵区",
      "dataTimestamp": "2026-12-22",
      "valuationStatus": "reliable",
      "prRatio": 2.3
    }
  }
}
```

说明：
- `price` / `marketCap` / `peTTM` / `pb` 是估值时点快照（非实时行情）；实时行情请自行拉取。
- `zoneOfPrice` 是按快照价落入的档位；按实时价判断时用 `zones` 自行比较。**边界约定**：`[min, max)` 左闭右开，等于 buyZone 落入偏低区、等于 watchLine 落入偏贵区、等于 fairHigh 落入极端定价；最后一档 `极端定价` 为 `[max, 9999]`。买价允许低于合理区间下沿（弹性折扣口径：buyCap = 保守情景市值 × safetyDiscount，0.9/0.8/0.7），此时四档依次为 `[0, buyZone)` 击球区、`[buyZone, watchLine)` 偏低区、`[watchLine, fairHigh)` 偏贵区、`[fairHigh, +∞)` 极端定价。
- **API 结构与向后兼容保证（2027-01-01 修订）**：`zones` **恒为四键对象** `{"击球区":[min,max],"偏低区":[...],"偏贵区":[...],"极端定价":[...]}`，每个值必为两个数值且四段均非零宽；`fairRange` 恒为 `[low, high]` 数值二元组；`midPoint` / `watchLine` 恒为数值；`buyZone` 恒为正数值（**绝不输出 0 或 null 破坏调用方除法**）；`actionableBuy` 恒为布尔值；`zoneOfPrice` 恒落在四档之一（快照价有效时）。
- **`actionableBuyZone`（2027-01-01 终审 P0-2 新增，零歧义可执行买价）**：仅当 `valuationStatus=reliable` 且 `actionableBuy=true` 时为可执行买价数值（等于 `buyZone`）；其余所有情况恒为 `null`。下游接入方判断“可执行击球区”应使用 `actionableBuy === true` 或 `actionableBuyZone != null`，不要仅用 `buyZone != null`（因参考买价也可能有数值）。
- **参考买价（`buyZoneType` 字段）**：作者语料案例（商汤案例 L8898：未来市值无法预测时仍按资产底 207 亿给出“参考买入价”）与牧原/伊利弹性折扣案例表明，非可靠区间不代表不给买价锚。因此：
  - `buyZoneType="actionable"`：`valuationStatus=reliable` 且 `actionableBuy=true`，为高确定性可执行买点（对应 `actionableBuyZone` 有数值）；
  - `buyZoneType="reference"`：`reference_only`（`bearCap × 弹性折扣 ÷ 股本` 的参考买价）或 `insufficient_anchor` 有正资产参考底（`downsideFloor.floorPrice > 0`，商汤口径直接使用资产底、不二次打折）时给出，`actionableBuy=false`、`actionableBuyZone=null`；
  - `buyZoneType="crisis_floor"`：`insufficient_anchor` 且 `floorPrice <= 0` 但每股净资产 `bps > 0` 时，按“破净不是底、危机情形参考 0.1PB”取危机极限底 `max(0.01, min(bps×0.1, price×0.25))`，`actionableBuy=false`、`actionableBuyZone=null`；**严禁用现价 100% 兜底**；
  - `buyZoneType="none"`：`bps <= 0`（资不抵债）时取 `0.01` 仅作结构占位（防下游除零，正常股价不会落入），`actionableBuy=false`、`actionableBuyZone=null`；
  - 仅旧数据缺字段时 `buyZoneType` 可能为 `null`，此时按 `actionableBuy` 与 `valuationStatus` 保守判断。
- `valuationStatus` 是估值可信度状态（2026-12-28 起）：`reliable`（正常）/ `reference_only`（利润锚失效、高负债低 ROE、或成长/产能终局依赖，区间仅参考）/ `insufficient_anchor`（归母净资产≤0 等无可靠锚，区间不可用）。`reference_only`/`insufficient_anchor` 时调用方不应把区间当目标价、也不应把击球区当买入信号。
- `prRatio` 是市赚率 PR=PE(TTM)/ROE(TTM)（语料收录口径，PR≈1 为合理，仅作交叉诊断）；`earningsPower` 字段含 `roeTTM/prRatio/note`。
- 2026-12-31 Case-First 新增字段（向后兼容）：`playbook`（作者案例方法族，如 CYCLE_UNIT/CYCLE_PROFIT/CASH_DIVIDEND/CAPACITY_UNIT/HIGH_DEBT/CONTRACT_MFG/SOTP/EVENT_TARGET/ASSET_FLOOR/BANK_PB/INSUFFICIENT 等）、`methodFamily`、`actionableBuy`（false 时 `buyZone` 为空，区间仅参考）、`valuationRecipe`（主/辅助透镜、公式步骤、caps、gaps）、`evidenceUsed`（证据输入及来源/质量）。`valuationStatus` 现由 Recipe 统一判定；`reference_only`/`insufficient_anchor` 或 `actionableBuy=false` 时调用方不得把区间/买点当买入信号。
- 2027-01-01 DriverTree 通用引擎新增（向后兼容可选字段）：`driverTree`（主营驱动算术树：业务单元 topology T1~T6/BRIDGE、叶变量三档 low/base/high 与单位换算步骤、±10% 敏感性、公式汇总）、`downsideFloor`（按案例口径计算的资产参考底：`equity_minus_ar_inv` 或 `equity_minus_inventory`，`formulaText` 明写算式；非破产精确清算价）、`oddsProfile`（参考赔率：`upsideBasePct`/`downsideFloorPct`/`oddsRatio`，系统指标非作者固定阈值）、`forensics`（净有息债/广义现金/还债年数与 8 项会计红旗）、`bullBearBalance`（多空理由与权重得分）、`thesisReview`（上期核心假设对照 verdict：strengthened/on_track/weakened/falsified）。`valuationRecipe.mode="driver_tree"` 表示由通用驱动引擎生成，`playbook` 形如 `DRIVER_T1` 等。
- `valuationMode`（可选）= `terminal_growth` 表示“赛道成长型微利/终局依赖”股（寒武纪式终局反推、靠猜），此时区间为概率情景、`valuationStatus` 必为 `reference_only`；未出现该字段为普通估值。
- `dataTimestamp` 是该股行情/取数日期（不是财报报告期）；`generatedAt` 是本次 API 生成时间（北京时间）。
- `dataAsOf` 是所有标的中最新的 `dataTimestamp`，`oldestDataTimestamp` 是最旧的；看门狗按 `dataAsOf` 判断新鲜度。
- 更新节奏：每周日 06:00（北京时间，`revalue.yml` schedule）全池重估一次；每日补估重试/缺失/失败/过期（默认 35 天）队列，并检测基本面数据指纹变化；估值跑成功一只即实时发布到本 API（不等整轮跑完），`generatedAt` 每次部署更新，`count` 在重估期间逐只增长。
- 该 API 不使用卖方一致预期/评级/目标价，前瞻假设为模型自建情景，详见各股详情页 `gaps` 与 `footer`。

## 生成一模一样的个股网页

`/<prefix>/v1/stocks/{code}.json` 与站点 `data/{code}.js` 中 `window.GUZHI["{code}"]` 的对象**字段完全一致**（是同一份数据去掉 JS 包装后的纯 JSON），因此包含生成 `guzhi.html?stock={code}` 所需的全部内容：
`code/name/market/symbol/dataTimestamp/shares/snapshot/fairRange/buyLine/midPoint/levels/zones/traps/segments/scenarios/peers/marketPricing/premiumDiscount/marketImplied/dataFingerprint/triggers/gaps/footer`（2026-12-28 起新增 `valuationStatus/valuationStatusReasons/earningsPower`）。

`dataFingerprint` 是估值时底座基本面数据（最新财务期/主要指标、业绩预告、分红、公司简况/行业）的 16 位指纹；每日 `detect_changes.py` 用它判断是否需要重估，不包含行情、估值历史等高频数据。

`premiumDiscount` 为可选对象 `{premium, discount}`：现价高于 fairHigh 时页面把 premium 整合进“一句话结论”并标红（点名“支撑现价的是预期与流动性而非已公开经营数据”，并给出市场给予溢价的具体理由；无理由则定位为流动性/主题炒作）；现价低于 fairLow 时把 discount 整合进“一句话结论”并标绿（折价对应的情况与公司具体理由、是否过度、修复条件）；价格在合理区间内不显示。

`marketImplied` 是程序按现价/TTM 净利率反推的“现价隐含要求”（非 LLM 生成）：`available/price/marketCap/ttmNetProfit/ttmRevenue/ttmNetMargin/currentPe/currentPs/cases[]/note`。`cases` 现按该股生态位动态 PE 三档（`profitMultiple` 字段标明所用 PE，例如代工 10/13/15x、消费 12/15/20x、周期 10x 基准；旧版 legacy 报告无生态位时回退 30/50/70x）给出 `requiredNetProfit/requiredRevenue/revenueMultiple`，仅作概率推演，不是目标价或估值结论。

外部项目复刻页面的方式：
1. 取 `guzhi.html` 模板（仓库 `assets/guzhi.html` 或站点 HTML），把数据加载改为请求 `/api/v1/stocks/{code}.json`；
2. 用返回的 JSON 直接渲染即可得到相同的区间、四档分区、结论、陷阱表、分部、情景、同业、触发器、缺口等全部内容；
3. 页面顶部的“实时”价格是浏览器另行获取的行情，API 不提供实时行情；外部项目可直接用 `snapshot.price`，或自行接入自己的实时行情源；
4. `generatedAt` 为北京时间（UTC+8）。

## 模板占位符与分区边界

- 详情 JSON 的 `zones[].conclusion`、`zones[].weighing`、`marketPricing` 文本中可能出现
  `{price}/{cap}/{pe}/{peFwd}/{pb}/{divYield}/{premium}` 占位符；页面 `guzhi.html` 会在渲染时用当前价/快照价计算并替换（`fillText`）。直接消费 API 的项目需要按同一公式替换，或自行展示原始文本时保留说明。
- 分区边界统一定义为 `[min, max)`：价格等于 `buyZone` 时落入偏低区，等于 `watchLine` 时落入偏贵区，等于 `fairHigh` 时落入极端定价；最后一档 `极端定价` 为 `[fairHigh, +∞)`。`zoneOfPrice` 按此规则生成。
- 仓库中的 `assets/guzhi.html` 含 `__GZ_LIVE_QUOTE_PRIMARY__` / `__GZ_LIVE_QUOTE_SECONDARY__` 行情端点占位符；外部复刻页面请使用构建后的 `output/guzhi.html` 或自行替换这两个占位符。
- 本系统不提供卖方一致预期/评级/目标价；前瞻数据为模型自建情景，详见各股 `gaps/footer`。
