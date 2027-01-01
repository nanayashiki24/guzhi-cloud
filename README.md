# 云端估值（估值专家 · 云端版）

A 股估值分析流水线：公网无鉴权数据源 → LLM 深度估值 → 静态网页（Cloudflare Pages）。

运行载体：
- **GitHub Actions**（公开仓库，分钟数不限；每个 shard job 限时 350 分钟）
- **Cloudflare Pages**（项目 `guzhi-cloud`，灰度站）
- **Cloudflare Worker cron**（`cloudflare/guzhi-cron.js`，只负责按点 `workflow_dispatch`）

## 目录

```
config.yaml                     非敏感默认配置（base_url/key/model 留空）
config.local.yaml               本地测试密钥（.gitignore，不入库）
requirements.txt                requests / pyyaml / openai
assets/                         index.html / guzhi.html / scan.html / _gen_scan_index.js
data/seed/                      公开种子
  pool_week.json                固定股票池（~2581 只）
  industry_map.json             行业映射（L1/L2/L3 + 行业名）
  concept_map.json              同花顺概念（代码 → 概念列表）
  biz_map.json                  主营构成名称（同业产品相似度）
  peer_mapping.json             小样本人工核对过的同业映射
  methodology.json              公司分类与方法论规则
  tdxhy.cfg                     行业原始配置（sync-ref 留档）
valuation_expert/
  data_sources/                 ★ 云端数据层（公网无鉴权源）
    quote.py                    公网实时行情（主）/ 备用行情源（兜底）
    finance.py                  主要指标 + 四类资产负债表（一般/银行/保险/证券）
    profile.py                  公司简况 + 本地行业映射
    dividend.py                 分红历史
    f9.py                       主营构成（公司披露）
    fetcher.py                  DataFetcher：fetch_all / format_data_context / peers
  batch_runner.py                估值流水线入口（pipeline.mode 分流 driver_tree / legacy）
  deconstructor.py               主营产品解构：业务角色、定价权、商业拓扑 T1~T6/BRIDGE 与动态检索计划
  dynamic_evidence.py            三级证据：公告直提优先 → 按需联网 JSON → quote 引文核验防幻觉
  formula_engine.py              安全 AST 算术树求值（LLM 零心算）+ 敏感性 + 5 条交叉透镜
  assumption_auditor.py          隐含假设审计：作者案例硬规则 vs system 系统护栏分层
  forensics.py                   收购者视角财务体检：净有息债/还债年数/资产参考底/8 红旗
  driver_pipeline.py             DriverTree 全流程编排（2~3 次 LLM 常规）
  thesis_tracker.py              跨期假设账本：上期核心假设兑现/证伪对照
  llm_client.py                  兼容 OpenAI API（含硬看门狗、推理强度、降级链）
  llm_breaker.py                 连续失败熔断（写 .batch_paused）
  validator.py / prompts.py / output_manager.py / method_routing.py ...
  references/                    方法论 md（12 篇）+ author-cases
docs/
  api.md                         静态 JSON API 文档（/api/v1/*）
scripts/
  preflight.py                   shard 前置预检（数据源 + LLM 最小请求）
  notify.py                      失败通知 webhook（可选）
  smoke_sources.py               数据源 + LLM 冒烟
  make_shards.py                 池 → Actions matrix 分片
  finalize_site.py               合并 shard 产物 → manifest/scan-index/guzhi.json → 部署
  publish_live.py                分片内实时发布：跑成功一只即合并进线上站点并部署
  gen_api_json.py                生成 output/api/guzhi.json
  cf_upload.py                   纯 Python Cloudflare Pages 直传
  audit_data.py                  S1~S6 体检
  daily_diff.py                  每日缺估 diff
  sync_ref.py                    月度刷新 industry_map（仅行业分类）
cloudflare/
  guzhi-cron.js                  CF Worker cron → workflow_dispatch
  wrangler.jsonc
.github/workflows/
  smoke.yml                      数据源冒烟
  revalue.yml                    全量/指定代码（prepare → matrix shard 实时发布 → finalize+deploy）
  daily.yml                      每日 diff（缺估自动补，分片内实时发布）
  finalize.yml                   站点重建/部署；每 2 小时同步旧版全量任务已完成的分片
  sync-ref.yml                   月度参考数据刷新
```

## 本地运行

```bash
pip install -r requirements.txt

# 1) 数据源 + LLM 冒烟
python scripts/smoke_sources.py --llm

# 2) 写 config.local.yaml（不入库）
# llm:
#   base_url: "<llm-base-url>"
#   api_key: "<api-key>"
#   model: "<model>"
#   reasoning_effort: "high"
#   max_tokens: 16384
#   timeout: 240
#   max_retries: 3
# endpoints:
#   quote_primary_host: "<primary-quote-host>"
#   live_quote_secondary_base: "<secondary-live-quote-url-prefix>"
#   quote_backup_url: "<backup-quote-url>"
#   finance_api_url: "<finance-api-url>"
#   dividend_api_url: "<dividend-api-url>"
#   profile_survey_url: "<profile-api-url>"
#   ths_profile_base: "<ths-highlight-base>"   # 同花顺看点（公司特点）
#   f9_host: "<depth-data-host>"
#   tdx_hosts: ["<tdx-host-1>", "<tdx-host-2>"]

# 3) 单只 / 批量
python main.py 600519
python main.py --batch examples.txt --label local-test

# 3b) 联网搜索补充（可选，所有个股；终局/微利股自动转为催化情景法）
python main.py 002261 --catalyst-file /path/to/catalyst.json   # JSON {code: 催化事实} 或纯文本（优先，不再搜索）
python main.py 002261 --search-supplement                       # 用 research 模型联网检索近期公开信息（云端：GUZHI_SEARCH_SUPPLEMENT=1）

# 4) 本地预览
python main.py --serve --port 8081
# → http://localhost:8081/index.html
# → http://localhost:8081/guzhi.html?stock=600519
```

## 数据源（全部公网无鉴权）

| 字段 | 来源 | 备注 |
|---|---|---|
| 实时行情（价/市值/PE/PB/52周/股本） | 公网行情接口（主）→ 备用源（兜底） | 无鉴权 |
| 财务 6 期（利润/资产负债/现金流/ROE/毛利率） | 公开财务数据接口（主要指标 + 四类资产负债表） | 累计口径，TTM 程序推算 |
| 公司简况（行业/主营/上市日） | 公开公司资料接口 + 本地 `industry_map` | — |
| 分红历史 | 公开分红数据接口 | — |
| 主营构成（SOTP 核心） | 公开主营构成接口 | 优先最近一期有成本/毛利率的数据 |
| 同业 / 行业映射 | `industry_map` + `concept_map` + `biz_map` + 实时行情 | 合成在 `data/seed/`；不使用卖方预测/评级 |
| 前瞻基准 | 近5年年度历史 + 单季运行率（累计差分）+ 业绩预告/公司指引 | 自建 bottom-up 情景，不使用卖方一致预期 |

已删除（原 NAS 版依赖、云端不需要）：私有 OAuth 数据源、外部搜索代理、资金流向/十大股东/北向资金/近期研报/近期新闻 5 个数据段、stage0 事件标记。

## GitHub Secrets / Variables

仓库 Settings → Secrets and variables → Actions：

| 名称 | 用途 |
|---|---|
| `GUZHI_ENDPOINTS_JSON` | 数据源端点 JSON（键名见 `valuation_expert/endpoints.py`，含 `pool_url`） |
| `GUZHI_LLM_BASE_URL` | LLM 网关 base URL（含 `/v1`） |
| `GUZHI_LLM_API_KEY` | LLM API Key |
| `GUZHI_LLM_MODEL` | 模型 ID |
| `GUZHI_LLM_FALLBACK_MODELS` | 可选：降级模型列表（逗号分隔） |
| `CLOUDFLARE_API_TOKEN` | CF API Token（Pages 编辑权限） |
| `CLOUDFLARE_ACCOUNT_ID` | CF Account ID |
| `CF_PAGES_PROJECT` | Pages 项目名（灰度用 `guzhi-cloud`） |
| `GUZHI_API_PREFIX` | JSON API 的公开路径前缀（随机值，不写入仓库） |
| `GUZHI_NOTIFY_WEBHOOK` | 可选：失败通知 webhook（支持飞书/Lark、Telegram 或通用 JSON POST） |
| `GUZHI_NOTIFY_CHAT_ID` | 可选：Telegram 专用 chat id |

Cloudflare Worker 侧（`guzhi-cron`）Secret/Variable：
- `GH_TOKEN`：fine-grained PAT，仅本仓库 Actions 读写
- `GITHUB_REPO`：`owner/repo`
- `GUZHI_SITE_BASE`：站点基址（可选，用于 12:00 新鲜度看门狗；缺失则跳过）

## 上线步骤（简版）

```bash
# 1) 建仓库并推送（注意：先确认 config.local.yaml 不在 git 里；本地历史也应已清理）
gh repo create <owner>/guzhi-cloud --public --source=. --push

# 2) 配 Secrets
gh secret set GUZHI_ENDPOINTS_JSON --body '{"quote_primary_host":"...","finance_api_url":"...",...}'
gh secret set GUZHI_LLM_BASE_URL --body "<llm-base-url>"
gh secret set GUZHI_LLM_API_KEY  --body "<api-key>"
gh secret set GUZHI_LLM_MODEL    --body "<model>"
gh secret set CLOUDFLARE_API_TOKEN --body "<CF token>"
gh secret set CLOUDFLARE_ACCOUNT_ID --body "<CF account>"
gh secret set CF_PAGES_PROJECT --body "guzhi-cloud"
gh secret set GUZHI_NOTIFY_WEBHOOK --body "<optional-webhook-url>"

# 3) 新建 CF Pages 项目 guzhi-cloud（Direct Upload，一次空部署即可建项目）

# 4) 部署 cron worker（先确认 CF 账号 cron trigger 配额有余量）
cd cloudflare
npx wrangler deploy
npx wrangler secret put GH_TOKEN      # fine-grained PAT，本仓库 Actions 读写
# wrangler.jsonc 补 vars：
#   GITHUB_REPO = "<owner>/guzhi-cloud"
#   GUZHI_SITE_BASE = "https://guzhi-cloud.pages.dev"

# 5) 验证
gh workflow run smoke.yml
gh workflow run revalue.yml -f codes="600519,002307" -f label=canary
```


## JSON API（地址前缀不公开）

- JSON API 会随站点部署，但路径前缀由 GitHub Secret `GUZHI_API_PREFIX` 控制，**仓库/文档/页面源码均不出现真实前缀**；完整地址只私下提供给调用方；
- 未设置 `GUZHI_API_PREFIX` 时部署脚本会跳过 API 上传；
- `cf_upload.py` 默认拒绝没有任何 `data/*.js` 的空站点部署，防止从空工作目录/空缓存误覆盖线上；仅首次初始化空 Pages 项目时显式加 `--allow-empty`；
- 端点结构见 [docs/api.md](docs/api.md)；更新节奏：每月 28 日全量 + 每日补估（含固定池新增、失败重试、过期刷新与基本面数据变化检测）。
- **跑成功一只即发布**：分片任务里的后台进程（`scripts/publish_live.py`）把已成功的标的实时合并进线上站点并部署，JSON API 随之增长，不等整轮跑完；整轮结束的 finalize 仍做一次全量合并部署兜底。

## 调度（CF Worker cron）

- 每月 28 日 09:00（北京时间）→ `revalue.yml`（prepare 预检 → shard 级 LLM 预检/快速失败 → 默认 50 只/片（开启联网搜索后约 4 分钟/只），max-parallel 1，片内逐只实时发布 → 统一部署锁 finalize）
- 每日 23:30 → `sync-pool.yml`（按参考项目固定池 JSON 同步 `data/seed/pool_week.json`）
- 每日 23:50 → `daily.yml`（优先重试队列 + 缺估/损坏/过期（默认 35 天）+ 基本面数据指纹变化 diff；超过阈值自动按 60 只/片分片执行，片内逐只实时发布）
- 每日 12:00 → 站点新鲜度看门狗（读 `data/scan-index.js`：`dataAsOf` 超过 35 天或数量低于阈值时自动重跑全量）
- 每月 10 日 09:10 → `sync-ref.yml`（刷新 `industry_map` 行业映射并提交回 `data/seed/`）
- 每 2 小时（偶数点 35 分起，由 Worker cron 触发；GitHub schedule 只做备份）→ `finalize.yml` 定时同步（仅当有旧版工作流的全量任务在跑时，把它已完成的分片补上线；新版工作流的分片自带实时发布，会直接跳过）

finalize 安全机制：
- 部署前从线上站点回填本地缺失的 `data/*.js`，避免 Actions cache 被清理导致站点缩水
- 部署保护：合并后数量 < 线上 × 95% 时中止部署（需 `--force-deploy` 才绕过）
- 实时发布只增不减：线上状态读不到、回填不完整、或发布目录标的数少于线上时，本轮不部署；发布失败不影响估值进程
- 聚合 `runs/*.json` 写 `output/retry_codes.txt`，daily 自动补跑失败/未完成代码
- 生成版本化静态 API（见 `docs/api.md`）：`/api/v1/guzhi.json`、`/api/v1/stocks/{code}.json`、`/api/v1/schema.json`

## 隐私 / 安全约定

- 仓库内不出现任何密钥、内网地址、OAuth token：`.env` / `config.local.yaml` / `output/` / `cache/` / `*.log` 均 gitignore
- 提交前自检：
  ```bash
  grep -rInE "api_key|api-key|secret|token|password" . \
    --exclude-dir=.git --exclude-dir=output --exclude-dir=data --exclude=config.local.yaml
  ```
- 工作流只通过 `${{ secrets.X }}` 注入环境变量，不打印密钥；日志过滤器会脱敏 URL/Key
- 联网搜索补充复用 LLM 网关 Secrets（`GUZHI_LLM_BASE_URL` / `GUZHI_LLM_API_KEY`，模型可用 `GUZHI_SEARCH_MODEL` 覆盖），**不新增/不硬编码任何搜索端点或 Key**；搜索失败日志同样经 `redact_text` 脱敏 URL/主机名/Key
- 公开仓建议开启：main 分支保护、Actions 第三方 action 固定 SHA、Actions fork PR 需审批、Secret scanning、最小权限 Token


## 长期运行与质量保护（2026-12 校准）

- LLM：区分认证/权限致命错误与临时错误；致命错误不重试并立即熔断；SDK 内部重试关闭；每次失败 attempt 计入熔断，支持连续失败阈值；每片带墙钟预算，超时转入重试队列。
- 调度：daily 与 revalue 共享部署并发组；取消的 revalue 不自动部署；daily 大缺口自动分片；计算 diff 前先回填线上 manifest；缓存仅在 finalize 成功后保存。
- 数据：进入 LLM 前校验价格/财务期数/行业；同业中位数使用标准中位数且排除本股；缺失行情/损坏文件进入重试；F9 主营缺失不得编造。
- 方法路由：按 `data/seed/methodology.json` 的优先级与关键词驱动；C4 使用真实股息率与多年利润稳定性；C7 优先年度/TTM 口径；C2 增加非金融高负债 ROE>25%/现金流检查；C5 仅使用 stage0 事件或公告事件词（避免“上市公司”误匹配）；C3 补齐 PCB。
- 质量审计：`audit_data.py` 输出宽度分布、分区分布、时间戳异常、gaps/traps/segments/peers 完整度等质量报告；部署白名单只发布页面/数据文件以及配置了 Secret 前缀的 API；`runs/`、`audit_report.json`、`retry_codes.txt` 永不进入公开站点。


## 单账号 cg2api 安全模式（2026-12）

- `config.yaml` 默认 `batch.wave_size: 1`、`llm.max_concurrency: 1`、`llm.min_interval_seconds: 3`，并支持环境变量 `GUZHI_LLM_MAX_CONCURRENCY` / `GUZHI_LLM_MIN_INTERVAL` 覆盖。
- `revalue.yml` / `daily.yml` 默认 `max-parallel: 1`、shard 大小分别 100 / 60；单账号/单出口 IP 时保持串行。
- Worker 在 `revalue.yml` 运行期间跳过 23:50 的 daily 调度，避免并发压测同一账号。
- 如后续增加多个账号且每个账号使用独立稳定出口 IP，可在观察无 429/403 后再提高并发；不要在同一 IP 上轮换多个账号。

- 历史估值分位/宏观：复用财务接口获取 PE/PB 历史分位（约2018年至今）与中国10年期国债收益率。
