# 静态 JSON API（只读）

站点每次 finalize 时原子生成，随页面同一次部署更新。

## 端点

| 端点 | 说明 |
|---|---|
| `GET /api/v1/guzhi.json` | 全部标的最新估值摘要（`items` 以股票代码为键） |
| `GET /api/v1/stocks/{code}.json` | 单只标的完整估值详情（与 `guzhi.html?stock=code` 同源） |
| `GET /api/v1/schema.json` | 字段说明与版本 |
| `GET /api/guzhi.json` | 兼容旧路径，与 `/api/v1/guzhi.json` 内容一致 |

CORS 全开放（`Access-Control-Allow-Origin: *`），无需鉴权；数据为静态文件，可直接
`fetch`/`curl`/定时抓取。

## `/api/v1/guzhi.json` 结构

```json
{
  "schemaVersion": "1.0",
  "generatedAt": "2026-12-22 15:30:00",
  "count": 2581,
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
      "watchLine": 23.3,
      "zones": {
        "击球区": [0, 16.3],
        "偏低区": [16.3, 23.3],
        "偏贵区": [23.3, 44.0],
        "极端定价": [44.0, 9999]
      },
      "zoneOfPrice": "偏贵区",
      "dataTimestamp": "2026-12-22"
    }
  }
}
```

说明：
- `price` / `marketCap` / `peTTM` / `pb` 是估值时点快照（非实时行情）；实时行情请自行拉取。
- `zoneOfPrice` 是按快照价落入的档位；按实时价判断时用 `zones` 自行比较。
- `dataTimestamp` 是该股数据日期。
- 更新节奏：每月 28 日全量重估；每日补估缺失/失败队列；`generatedAt` 每次部署更新。
- 该 API 不使用卖方一致预期/评级/目标价，前瞻假设为模型自建情景，详见各股详情页 `gaps` 与 `footer`。

## 生成一模一样的个股网页

`/api/v1/stocks/{code}.json` 与站点 `data/{code}.js` 中 `window.GUZHI["{code}"]` 的对象**字段完全一致**（是同一份数据去掉 JS 包装后的纯 JSON），因此包含生成 `guzhi.html?stock={code}` 所需的全部内容：
`code/name/market/symbol/dataTimestamp/shares/snapshot/fairRange/buyLine/midPoint/levels/zones/traps/segments/scenarios/peers/marketPricing/triggers/gaps/footer`。

外部项目复刻页面的方式：
1. 取 `guzhi.html` 模板（仓库 `assets/guzhi.html` 或站点 HTML），把数据加载改为请求 `/api/v1/stocks/{code}.json`；
2. 用返回的 JSON 直接渲染即可得到相同的区间、四档分区、结论、陷阱表、分部、情景、同业、触发器、缺口等全部内容；
3. 页面顶部的“实时”价格是浏览器另行获取的行情，API 不提供实时行情；外部项目可直接用 `snapshot.price`，或自行接入自己的实时行情源；
4. `generatedAt` 为北京时间（UTC+8）。
