# 数据底座字典（raw_data）

对应实现：`valuation_expert/data_sources/fetcher.py::DataFetcher.fetch_all`。机器可读版本：`data/seed/data_dictionary.json`。

## 顶层字段

| 字段 | 来源 | 关键子字段/口径 |
|---|---|---|
| `code/market/symbol/name` | 标准化工具 | 6 位代码、交易所、行情名 |
| `quote` | 腾讯/新浪公开行情 | `price` 元、`market_cap` 亿、`total_shares` 亿、`pe_ttm`、`pb`、`eps`、`bps`、`high52/low52`、`change_pct`、可选 `dividend_yield` |
| `profile` | 公开公司资料 | `industry`（一级行业）、`main_business`、`listing_date`、`sectors`、`industry_csrc` |
| `finance.income` | 公开财务接口 | 近 6 期累计：`period/revenue/net_profit/deduct_profit/gross_margin/eps/roe/net_profit_yoy/revenue_yoy` |
| `finance.balance` | 公开财务接口 | `parent_equity/minority_equity/total_assets/total_liabilities/debt_ratio/monetary_funds/contract_liab/other_equity_tool/accounts_rece/inventory/fixed_asset/cip/short_loan/long_loan/bond_payable/lease_liab/current_liab_1y/accounts_payable`；银行/保险/证券仅 BAL_COMMON，无一般企业有息负债明细 |
| `finance.cashflow` | 公开财务接口 | `ocf/capex/fcf/netcash_invest/netcash_finance`（`capex=CONSTRUCT_LONG_ASSET`, `fcf=ocf-capex`） |
| `finance.ttm` | 程序推算 | `period/eps/net_profit/revenue/ocf` |
| `finance.annual` | 公开财务接口 | 近 10 个完整年度（含 `net_profit/gross_margin/roe/ocf/debt_ratio/capex/fcf`） |
| `finance.quarterly` | 程序差分 | 单季运行率（`revenue/net_profit/...`） |
| `dividend` | 公开分红接口 | `date/cash_div_per_10/stock_div_per_10/progress/ex_date/plan` |
| `segments` | 公开主营构成 | `category/item/revenue/cost/gross_profit/gross_margin/revenue_pct/period`（最近一期优先含成本/毛利率） |
| `forecast` | 公开业绩预告 | `notice_date/report_date/type/finance/amount_lower/amount_upper/yoy_lower/yoy_upper/content`（非卖方一致预期） |
| `valuation_history` | 公开估值分析 | `period_start/end/trading_days/span_days/short_history/note`；`pe_ttm/pb_mrq/ps_ttm` 的 `current/median/p10/p90/min/max/percentile` |
| `macro` | 公开宏观接口 | `yield_10y`（%）、`date`、`source` |
| `highlight` | 同花顺看点（`ths_profile_base`，仅 Secret/local config） | `describe/base_business/business_nature/tags/industry_l3/concept_top` |
| `peers` | 独立获取（不在 fetch_all） | `code/name/price/pe_ttm/pb/market_cap/financial` |
| `_fetch_errors` | fetcher | 失败数据源名单；部分模块异常被吞，可能为空但字段缺失 |

## 底座缺失、必须靠搜索/公开事实代理的输入

出栏量/销量/产量/交付量、产品价格/ASP/单 P 价格/头均市值/吨价、单位成本/完全成本、产能利用率、产能/算力 P 数/在建产能/投产时点、订单/客户/市场份额/渗透率/TAM、有息负债到期结构、分部净利润/资产、行业供需/库存/商品价格。

## 数据读取注意

- `method_routing` 中读取 `news` / `stage0_events` 的分支当前为死代码（云端不产出）。
- `config.data.cache` 目前未实现缓存；搜索证据缓存应在 evidence 层实现。
- 日志/输出中禁止出现真实端点与密钥；同名端点只通过 Secret / `config.local.yaml` 注入。
