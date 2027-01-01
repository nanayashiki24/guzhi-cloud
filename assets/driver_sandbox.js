// 通用估值沙盘与赔率工具（纯函数，浏览器与 Node 共用，不用 eval）
(function (root) {
  "use strict";

  // 受限四则表达式解析器：支持 数字、变量名、+ - * / ( ) 与 min(a,b)/max(a,b)
  function tokenize(expr) {
    var s = String(expr || ""), i = 0, toks = [];
    while (i < s.length) {
      var c = s[i];
      if (c === " " || c === "\t" || c === "\n") { i++; continue; }
      if (c === "+" || c === "-" || c === "*" || c === "/" || c === "(" || c === ")" || c === ",") {
        toks.push({ t: c }); i++; continue;
      }
      if ((c >= "0" && c <= "9") || c === ".") {
        var j = i;
        while (j < s.length && ((s[j] >= "0" && s[j] <= "9") || s[j] === ".")) j++;
        var num = parseFloat(s.slice(i, j));
        if (!isFinite(num)) throw new Error("bad number");
        toks.push({ t: "num", v: num }); i = j; continue;
      }
      if ((c >= "a" && c <= "z") || (c >= "A" && c <= "Z") || c === "_") {
        var k = i;
        while (k < s.length && ((s[k] >= "a" && s[k] <= "z") || (s[k] >= "A" && s[k] <= "Z") || (s[k] >= "0" && s[k] <= "9") || s[k] === "_")) k++;
        toks.push({ t: "id", v: s.slice(i, k) }); i = k; continue;
      }
      throw new Error("unexpected char: " + c);
    }
    return toks;
  }

  function evalExpr(expr, env) {
    var toks = tokenize(expr), pos = 0;
    function peek() { return toks[pos] || { t: "end" }; }
    function next() { return toks[pos++]; }
    function expect(t) { var x = next(); if (x.t !== t) throw new Error("expect " + t); return x; }

    function parseExpr() {
      var v = parseTerm();
      while (peek().t === "+" || peek().t === "-") {
        var op = next().t, r = parseTerm();
        v = (op === "+") ? v + r : v - r;
      }
      return v;
    }
    function parseTerm() {
      var v = parseFactor();
      while (peek().t === "*" || peek().t === "/") {
        var op = next().t, r = parseFactor();
        if (op === "/") { if (Math.abs(r) < 1e-12) throw new Error("div by zero"); v = v / r; }
        else v = v * r;
      }
      return v;
    }
    function parseFactor() {
      var p = peek();
      if (p.t === "+") { next(); return parseFactor(); }
      if (p.t === "-") { next(); return -parseFactor(); }
      if (p.t === "num") { next(); return p.v; }
      if (p.t === "(") { next(); var v = parseExpr(); expect(")"); return v; }
      if (p.t === "id") {
        next();
        if (peek().t === "(") {
          next();
          var a = parseExpr(), args = [a];
          while (peek().t === ",") { next(); args.push(parseExpr()); }
          expect(")");
          if (p.v === "min") return Math.min.apply(Math, args);
          if (p.v === "max") return Math.max.apply(Math, args);
          throw new Error("func not allowed: " + p.v);
        }
        if (!Object.prototype.hasOwnProperty.call(env, p.v)) throw new Error("unknown var: " + p.v);
        return Number(env[p.v]);
      }
      throw new Error("unexpected token");
    }

    var out = parseExpr();
    if (peek().t !== "end" || !isFinite(out)) throw new Error("trailing tokens or non-finite");
    return out;
  }

  function moneyUnitFactor(unit) {
    var u = String(unit || "").replace(/\s+/g, "");
    if (u.indexOf("/") >= 0 || u.indexOf("%") >= 0) return 1.0;
    if (u.indexOf("亿") === 0) return 1.0;
    if (u.indexOf("千万") === 0) return 1e7 / 1e8;
    if (u.indexOf("百万") === 0) return 1e6 / 1e8;
    if (u.indexOf("十万") === 0) return 1e5 / 1e8;
    if (u.indexOf("万") === 0) return 1e4 / 1e8;
    if (u.indexOf("千") === 0) return 1e3 / 1e8;
    if (u === "元" || u.indexOf("元") === 0) return 1.0 / 1e8;
    return 1.0;
  }

  function scenarioVal(v, scen, overrides) {
    var hasOv = overrides && Object.prototype.hasOwnProperty.call(overrides, v.id);
    var x = hasOv ? Number(overrides[v.id]) : Number((scen === "bear") ? v.low : (scen === "bull") ? v.high : v.base);
    if (!isFinite(x)) return 0;
    if (!hasOv && v.direction === "lower_better") {
      if (scen === "bear") x = Number(v.high);
      else if (scen === "bull") x = Number(v.low);
    }
    var uStr = String(v.unit || "").replace(/\s+/g, "");
    var isMoney = uStr.indexOf("/") < 0 && uStr.indexOf("%") < 0
      && (uStr.indexOf("亿元") >= 0 || uStr.indexOf("万元") >= 0 || uStr === "元" || uStr === "亿" || uStr === "万");
    if (!v.unitAlreadyYi && isMoney) {
      x = x * moneyUnitFactor(v.unit);
    }
    return isFinite(x) ? x : 0;
  }

  // 输入 driverTree + 用户覆盖的变量值 {varId: newBase}，返回试算结果（与 Python profit_basis 口径一致）
  function simulateTree(dt, overrides) {
    overrides = overrides || {};
    if (!dt) return null;
    var units = dt.businessUnits || [];
    var byUid = {};
    (dt.variables || []).forEach(function (v) {
      var scope = v.unitScope || (units[0] && units[0].id);
      if (!byUid[scope]) byUid[scope] = [];
      byUid[scope].push(v);
    });
    var minorRatio = Number(dt.minorityRatio || 0);
    var bridgeItems = dt.bridgeItems || [];
    var valMode = dt.valuationMode || "pe";

    function isParentBasis(u, list) {
      if (u.profitBasis === "parent" || u.profitBasis === "pre_minority") return u.profitBasis === "parent";
      if (u.profitMode === "unit_profit_direct") {
        return list.some(function (v) { return v.sourceType === "derived_proxy"; });
      }
      return list.some(function (v) {
        var lbl = (v.label || "") + (v.id || "");
        if ((v.sourceType === "fact_base" || v.role === "profit") && lbl.indexOf("归母") >= 0) return true;
        if (lbl.indexOf("归母净利率") >= 0) return true;
      });
    }

    function calcFor(scen) {
      var uProfits = [], uParent = [], uDirect = [], uByIdProfit = {};
      units.forEach(function (u) {
        var list = byUid[u.id] || [];
        var env = {};
        list.forEach(function (v) {
          env[v.id] = scenarioVal(v, scen, overrides);
        });
        if (u.profitExpr) {
          try {
            var pv = evalExpr(u.profitExpr, env);
            uProfits.push(pv);
            uByIdProfit[u.id] = pv;
            var mf = isParentBasis(u, list) ? 1 : (1 - minorRatio);
            uParent.push(pv * mf);
            u._lastParentP = pv * mf;
          } catch (e) {}
        } else if (u.mcapExpr) {
          try { uDirect.push(evalExpr(u.mcapExpr, env)); u._lastDirectM = uDirect[uDirect.length - 1]; } catch (e) {}
        }
      });
      var bAdj = 0;
      bridgeItems.forEach(function (b) {
        var isDed = (Number(b.sign) < 0 || b.effect === "deduct");
        var sign = isDed ? -1 : 1;
        var vv = scenarioVal({ id: b.id, low: b.low, base: b.base, high: b.high, unit: b.unit || "亿元", direction: isDed ? "lower_better" : b.direction }, scen, overrides);
        bAdj += sign * Math.abs(vv);
      });
      var mcap = null;
      if (valMode === "direct_mcap" || valMode === "dividend_bond") {
        if (uDirect.length) mcap = uDirect.reduce(function (a, b) { return a + b; }, 0);
      } else if (valMode === "sotp_pe") {
        var tot = 0;
        units.forEach(function (u) {
          var peKey = (scen === "bear") ? "low" : (scen === "bull") ? "high" : "base";
          if (u.profitExpr && u._lastParentP != null) {
            var peV = (u.pe && u.pe[peKey] != null) ? u.pe[peKey] : (u.pe && u.pe.base ? u.pe.base : 15);
            tot += Math.max(0, u._lastParentP) * Number(peV);
          } else if (u.mcapExpr && u._lastDirectM != null) {
            tot += u._lastDirectM;
          }
        });
        var pe = dt.pe || {};
        var peG = (scen === "bear" ? pe.low : (scen === "bull" ? pe.high : pe.base)) || pe.base || 12;
        tot += bAdj * Number(peG);
        tot += Number(dt.associateIncomeYi || 0) * Number(peG);
        mcap = tot;
      } else {
        var parentPTot = uParent.reduce(function (a, b) { return a + b; }, 0) + bAdj + Number(dt.associateIncomeYi || 0);
        var pe = dt.pe || {};
        var peVal = (scen === "bear" ? pe.low : (scen === "bull" ? pe.high : pe.base));
        if (peVal == null) peVal = pe.base || 15;
        mcap = parentPTot * Number(peVal) + uDirect.reduce(function (a, b) { return a + b; }, 0);
      }
      return (mcap != null && isFinite(mcap) && mcap > 0) ? mcap : null;
    }
    var bear = calcFor("bear"), base = calcFor("base"), bull = calcFor("bull");
    return { bearCap: bear, baseCap: base, bullCap: bull };
  }

  function fmt(x, nd) {
    if (x == null || !isFinite(Number(x))) return "—";
    var n = Number(x);
    return nd != null ? n.toFixed(nd) : (Math.abs(n) >= 100 ? n.toFixed(1) : String(Math.round(n * 100) / 100));
  }

  function renderDriverSandbox(d) {
    var box = document.getElementById("driverSandboxBox");
    if (!box) return;
    var dt = d.driverTree || (d.valuationRecipe && d.valuationRecipe.driverTree);
    if (!dt || !dt.variables || !dt.variables.length) {
      box.style.display = "none";
      return;
    }
    box.style.display = "block";
    var shares = Number(d.shares || (d.snapshot && d.snapshot.marketCap / d.snapshot.price) || 1);
    var curPrice = (d.snapshot && d.snapshot.price) ? Number(d.snapshot.price) : 0;
    var state = {};
    var html = '<h3 style="margin-top:0">数量关系交互沙盘（拖动滑块试算假设）</h3>' +
      '<p class="small">主透镜：' + escapeHtml(dt.title || "主营驱动") + ' ｜ 商业拓扑：' + escapeHtml(dt.topology || "") +
      (dt.whyNotVolumePrice ? ' ｜ 建模说明：' + escapeHtml(dt.whyNotVolumePrice) : '') + '</p>' +
      '<p class="small">基准结果由 Python 确定性计算；此处拖动仅作本地假设试算，不改变报告数值。虚线/下方显示的是当前输入下的基准三档。</p>' +
      '<div id="sbResult" class="card" style="margin:10px 0;background:#f8fafc"></div><div id="sbSliders"></div>';

    if (d.bullBearBalance && (d.bullBearBalance.bullArgs.length || d.bullBearBalance.bearArgs.length)) {
      var bb = d.bullBearBalance;
      html += '<h3>多空权重建模（程序核分）</h3><div class="two cf">' +
        '<div class="card"><b class="green">看多依据（权重合计 ' + escapeHtml(String(bb.bullScore || 0)) + '）</b><ul>' +
        (bb.bullArgs || []).map(function (x) { return '<li>' + escapeHtml(x.point || "") + ' <span class="small">(权重' + escapeHtml(String(x.weight || 0)) + (x.evidence ? '｜' + escapeHtml(x.evidence) : '') + ')</span></li>'; }).join("") + '</ul></div>' +
        '<div class="card mlast"><b class="red">看空/风险依据（权重合计 ' + escapeHtml(String(bb.bearScore || 0)) + '）</b><ul>' +
        (bb.bearArgs || []).map(function (x) { return '<li>' + escapeHtml(x.point || "") + ' <span class="small">(权重' + escapeHtml(String(x.weight || 0)) + (x.evidence ? '｜' + escapeHtml(x.evidence) : '') + ')</span></li>'; }).join("") + '</ul></div></div>' +
        (bb.verdict ? '<p class="small">权衡结论：' + escapeHtml(bb.verdict) + '</p>' : '');
    }
    if (d.forensics && d.forensics.redFlags && d.forensics.redFlags.length) {
      html += '<p class="small"><b>财务排雷红旗（' + d.forensics.redFlags.length + '）</b>：' +
        d.forensics.redFlags.map(function (f) { return '<span style="display:inline-block;background:#fef3f2;color:#b42318;padding:2px 8px;border-radius:10px;margin:3px 4px 0 0;font-size:12px">' + escapeHtml(f.note || f.code) + '</span>'; }).join("") + '</p>';
    }
    if (d.thesisReview && d.thesisReview.summary) {
      var tvColor = d.thesisReview.verdict === "falsified" ? "#b42318" : "#344054";
      html += '<p class="small" style="color:' + tvColor + '"><b>跨期假设追踪：</b>' + escapeHtml(d.thesisReview.summary) + '</p>';
    }
    box.innerHTML = html;

    function escapeHtml(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }

    var slidersHtml = "";
    (dt.variables || []).forEach(function (v, idx) {
      var lo = (v.low != null) ? Number(v.low) : Number(v.base) * 0.7;
      var hi = (v.high != null) ? Number(v.high) : Number(v.base) * 1.3;
      if (lo > hi) { var t = lo; lo = hi; hi = t; }
      var minV = lo * 0.85, maxV = hi * 1.15;
      if (minV >= maxV || maxV <= 0) { minV = 0; maxV = Math.max(hi * 1.5, 1); }
      var step = (maxV - minV) / 200;
      var init = Number(v.base != null ? v.base : lo);
      state[v.id] = init;
      slidersHtml += '<div style="margin:8px 0;font-size:13px">' +
        '<div><b>' + escapeHtml(v.label) + '</b>（' + escapeHtml(v.unit || "") + '）：<span id="sbv_' + idx + '" class="blue">' + fmt(init, 3) + '</span> ' +
        '<span class="small">（基准 ' + escapeHtml(fmt(v.base, 3)) + '，区间 ' + escapeHtml(fmt(v.low, 3)) + '~' + escapeHtml(fmt(v.high, 3)) + '）</span></div>' +
        '<input type="range" id="sbs_' + idx + '" min="' + minV.toFixed(6) + '" max="' + maxV.toFixed(6) + '" step="' + (step > 0 ? step.toFixed(6) : "0.01") + '" value="' + init.toFixed(6) + '" style="width:100%">' +
        '</div>';
    });
    document.getElementById("sbSliders").innerHTML = slidersHtml;

    function refresh() {
      var r = simulateTree(dt, state);
      var note = "";
      if (r) {
        var bP = r.bearCap != null ? fmt(r.bearCap / shares, 2) : "—";
        var mP = r.baseCap != null ? fmt(r.baseCap / shares, 2) : "—";
        var hP = r.bullCap != null ? fmt(r.bullCap / shares, 2) : "—";
        var up = (r.baseCap != null && curPrice > 0) ? fmt((r.baseCap / shares / curPrice - 1) * 100, 1) + "%" : "—";
        note = '<div style="font-size:14px"><b>试算三档市值（亿元）</b>：悲观 <b>' + fmt(r.bearCap, 1) + '</b> ｜ 中性 <b class="blue">' + fmt(r.baseCap, 1) + '</b> ｜ 乐观 <b>' + fmt(r.bullCap, 1) + '</b><br>' +
          '<b>对应股价</b>：' + bP + ' ~ <b>' + mP + '</b> ~ ' + hP + ' 元（相对现价 ' + fmt(curPrice, 2) + ' 元中性空间 ' + up + '）' +
          '<div class="small">报告原始基准市值（亿元）：' + (d.scenarios ? fmt(d.scenarios.bearCap, 1) + ' / ' + fmt(d.scenarios.baseCap, 1) + ' / ' + fmt(d.scenarios.bullCap, 1) : "—") + '</div></div>';
      } else {
        note = '<div class="small">当前输入下算术树未得到正市值（如出现亏损情景，区间参考意义有限）。</div>';
      }
      document.getElementById("sbResult").innerHTML = note;
    }

    (dt.variables || []).forEach(function (v, idx) {
      var el = document.getElementById("sbs_" + idx);
      var lbl = document.getElementById("sbv_" + idx);
      if (!el) return;
      var handler = function () {
        state[v.id] = parseFloat(el.value);
        lbl.innerHTML = fmt(state[v.id], 3);
        refresh();
      };
      if (el.addEventListener) el.addEventListener("input", handler); else el.onchange = handler;
    });
    refresh();
  }

  var api = { evalExpr: evalExpr, simulateTree: simulateTree, renderDriverSandbox: renderDriverSandbox };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.GUZHI_SANDBOX = api;
})(typeof window !== "undefined" ? window : globalThis);
