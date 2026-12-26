// 生成器：扫描 data/ 下全部标的，输出 data/scan-index.js（单文件含每只股票的价格区边界与快照）。
// scan.html 只需加载这一个文件即可分区，无需逐个请求 590 个 .js。
// 运行：node data/_gen_scan_index.js
const fs = require('fs');
const path = require('path');

const dir = __dirname;
const files = fs.readdirSync(dir).filter(f => /^[0-9]{6}\.js$/.test(f));
const win = { GUZHI: {} };
const items = [];
let skipped = 0;

for (const f of files) {
  const code = f.replace('.js', '');
  try {
    const c = fs.readFileSync(path.join(dir, f), 'utf8');
    const fn = new Function('window', c + '\nreturn window.GUZHI["' + code + '"];');
    const d = fn(win);
    if (!d || !d.snapshot || !d.snapshot.price || !Array.isArray(d.zones) || !d.zones.length) {
      skipped++;
      continue;
    }
    // 只保留分区与展示必需字段，控制体积。
    items.push({
      code: d.code,
      name: d.name,
      market: d.market,
      symbol: d.symbol,
      snapPrice: d.snapshot.price,
      marketCap: d.snapshot.marketCap,
      pe: d.snapshot.peTTM,
      pb: d.snapshot.pb,
      divYield: d.snapshot.divYield,
      midPoint: d.midPoint,
      buyZone: d.levels ? d.levels.buyZone : (d.buyLine ? d.buyLine.zone : null),
      watchLine: d.levels ? d.levels.watchLine : null,
      fairHigh: d.levels ? d.levels.fairHigh : (d.fairRange ? d.fairRange.high : null),
      zones: d.zones.map(z => ({ min: z.min, max: z.max, label: z.label, tone: z.tone })),
      ts: d.dataTimestamp
    });
  } catch (e) {
    skipped++;
  }
}

items.sort((a, b) => (a.code < b.code ? -1 : 1));

const tsVals = items.map(x => String(x.ts || '').slice(0, 10)).filter(Boolean).sort();
const dataAsOf = tsVals.length ? tsVals[tsVals.length - 1] : '';
const oldestTs = tsVals.length ? tsVals[0] : '';
const out =
  'window.GUZHI_SCAN = window.GUZHI_SCAN || {};\n' +
  'window.GUZHI_SCAN.builtAt = "' + new Date().toISOString().slice(0, 19).replace('T', ' ') + '";\n' +
  'window.GUZHI_SCAN.dataAsOf = "' + dataAsOf + '";\n' +
  'window.GUZHI_SCAN.oldestDataTimestamp = "' + oldestTs + '";\n' +
  'window.GUZHI_SCAN.items = ' + JSON.stringify(items) + ';\n';

fs.writeFileSync(path.join(dir, 'scan-index.js'), out, 'utf8');
console.log('scan-index.js generated: ' + items.length + ' items, skipped ' + skipped + '.');
