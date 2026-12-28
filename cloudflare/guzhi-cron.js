// 云端估值定时触发器（Cloudflare Worker cron → GitHub Actions workflow_dispatch）
//
// 说明：GitHub 自带 schedule 不可靠（kanpan 项目已验证），这里用 CF Worker cron 当闹钟：
//   - 每月 28 日 09:00（北京时间）：revalue.yml（全量重估）
//   - 每日 23:50（北京时间）：daily.yml（缺估 diff）
//   - 每月 10 日 09:10（北京时间）：sync-ref.yml（刷新行业映射 / F9 同业前瞻）
// 安全：只持有一个 GH_TOKEN（fine-grained PAT，仅本仓库 Actions 读写）；无 fetch 处理器。

const API = "https://api.github.com";
const WINDOW_MIN = 9;

function beijingNow(timestamp) {
  const d = new Date(timestamp + 8 * 3600 * 1000);
  return {
    day: d.getUTCDate(),
    minutes: d.getUTCHours() * 60 + d.getUTCMinutes(),
    date: `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}-${String(d.getUTCDate()).padStart(2, "0")}`,
  };
}

function hit(hhmm, minutes) {
  const [h, m] = hhmm.split(":").map(Number);
  const delta = minutes - (h * 60 + m);
  return delta >= 0 && delta <= WINDOW_MIN;
}

function repoOf(env) {
  const v = env && env.GITHUB_REPO;
  if (!v) throw new Error("[guzhi-cron] missing GITHUB_REPO");
  return String(v);
}

async function gh(env, path, init = {}) {
  return fetch(API + path, {
    ...init,
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "guzhi-cron",
      ...(init.headers || {}),
    },
  });
}

async function hasActiveRun(env, workflow) {
  try {
    const r = await gh(env, `/repos/${repoOf(env)}/actions/workflows/${workflow}/runs?branch=main&per_page=10`);
    if (!r.ok) return false;
    const runs = (await r.json()).workflow_runs || [];
    const now = Date.now();
    return runs.some((x) =>
      ["queued", "in_progress", "waiting", "pending", "requested"].includes(x.status) ||
      now - Date.parse(x.created_at) < 20 * 60000);
  } catch {
    return false;
  }
}

async function siteHealth(env) {
  const base = env && env.GUZHI_SITE_BASE;
  if (!base) return;
  try {
    // JSON API 不再公开发布；改读站点公开的 scan-index.js（页面本身使用的数据文件）
    const r = await fetch(String(base).replace(/\/+$/, "") + "/data/scan-index.js", {
      headers: { "User-Agent": "guzhi-cron" },
    });
    if (!r.ok) {
      console.log(`[guzhi-cron] site health: HTTP ${r.status}`);
      if (await hasActiveRun(env, "revalue.yml")) return;
      await dispatch(env, "revalue.yml", { label: "watchdog-site-error" });
      return;
    }
    const js = await r.text();
    const m = js.match(/window\.GUZHI_SCAN\.dataAsOf\s*=\s*"([^"]*)"/);
    const asOf = String((m && m[1]) || "").slice(0, 10);
    // 以数据日期(dataAsOf)判断新鲜度；builtAt 只是生成时间，daily 更新 1 只也会变新
    const stamped = asOf ? Date.parse(asOf + "T00:00:00+08:00") : NaN;
    const ageDays = Number.isFinite(stamped) ? (Date.now() - stamped) / 86400000 : 999;
    const count = (js.match(/"code"\s*:/g) || []).length;
    const staleDays = Number(env.GUZHI_STALE_DAYS || 35);
    const minCount = Number(env.GUZHI_MIN_COUNT || 0);
    const healthy = ageDays <= staleDays && count > 0 && (!minCount || count >= minCount);
    if (healthy) return;
    console.log(`[guzhi-cron] site stale: ageDays=${ageDays.toFixed(1)} count=${count} min=${minCount}`);
    if (await hasActiveRun(env, "revalue.yml")) return;
    await dispatch(env, "revalue.yml", { label: "watchdog-stale" });
  } catch (e) {
    console.log(`[guzhi-cron] site health error: ${String(e).slice(0, 80)}`);
  }
}

async function hasRecentRun(env, workflow, minutes) {
  try {
    const r = await gh(env, `/repos/${repoOf(env)}/actions/workflows/${workflow}/runs?branch=main&per_page=5`);
    if (!r.ok) return false;
    const data = await r.json();
    const since = Date.now() - minutes * 60000;
    return (data.workflow_runs || []).some((x) =>
      ["queued", "in_progress", "waiting", "pending", "requested"].includes(x.status) ||
      (x.conclusion === "success" && Date.parse(x.created_at) >= since));
  } catch {
    return false;
  }
}

async function dispatch(env, workflow, inputs) {
  const body = { ref: "main" };
  if (inputs) body.inputs = inputs;
  const r = await gh(env, `/repos/${repoOf(env)}/actions/workflows/${workflow}/dispatches`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!r.ok) throw new Error(`dispatch ${workflow} failed: HTTP ${r.status}`);
  console.log(`[guzhi-cron] dispatch ${workflow}${inputs ? " " + JSON.stringify(inputs) : ""} -> ${r.status}`);
}

export default {
  async scheduled(event, env) {
    const bj = beijingNow(event.scheduledTime);

    if (bj.day === 28 && hit("09:00", bj.minutes)) {
      if (!(await hasRecentRun(env, "revalue.yml", 120))) {
        await dispatch(env, "revalue.yml", { label: `full-${bj.date.replace(/-/g, "")}` });
        console.log("[guzhi-cron] monthly full revalue dispatched");
      }
      return;
    }

    if (hit("23:30", bj.minutes)) {
      if (!(await hasRecentRun(env, "sync-pool.yml", 180))) {
        await dispatch(env, "sync-pool.yml", {});
      }
      return;
    }

    if (hit("23:50", bj.minutes)) {
      // 月度全量正在跑时跳过 daily，避免单账号/单出口被并发压测
      if (await hasActiveRun(env, "revalue.yml")) {
        console.log("[guzhi-cron] revalue active, skip daily");
        return;
      }
      if (!(await hasRecentRun(env, "daily.yml", 60))) {
        await dispatch(env, "daily.yml", {});
      }
      return;
    }

    if (bj.day === 10 && hit("09:10", bj.minutes)) {
      if (!(await hasRecentRun(env, "sync-ref.yml", 180))) {
        await dispatch(env, "sync-ref.yml", {});
      }
      return;
    }

    // 全量任务进行中：偶数点 35~44 分触发 finalize 定时同步已完成分片。
    // GitHub 自带 schedule 实测不可靠（有漏触发），这里用每 5 分钟都跑的 Worker 当闹钟；
    // finalize 自己判断新旧工作流：新版分片内已逐只实时发布，会直接跳过，不会重复部署。
    const bjHour = Math.floor(bj.minutes / 60);
    const bjMin = bj.minutes % 60;
    if (bjHour % 2 === 0 && bjMin >= 35 && bjMin < 45) {
      if (await hasActiveRun(env, "revalue.yml")) {
        if (!(await hasRecentRun(env, "finalize.yml", 100))) {
          await dispatch(env, "finalize.yml", { auto: "1" });
        }
      }
      return;
    }

    if (hit("12:00", bj.minutes)) {
      await siteHealth(env);
    }
  },
};
