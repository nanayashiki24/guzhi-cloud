"""2027-01-01 修复轮：Recipe caps 豁免、量级门禁、SOTP 门禁、透镜行补全、买点折扣统一、前端契约。"""
from __future__ import annotations

from valuation_expert.batch_runner import apply_author_buy_levels, ensure_lens_cross_rows
from valuation_expert.data_profile import build_profile, compute_peer_medians
from valuation_expert.recipes import ValuationRecipe, LensResult, _clamp_width, _sanity_caps, build_recipe
from valuation_expert import validator as vmod
from valuation_expert.validator import BANNED_PATTERNS, Validator

from test_case_first_pipeline import _raw, _ev


def _lens_obj(caps, status="reliable", cls="C0_general", playbook="GENERAL", equity=50.0, np_ttm=0.3,
              forward=None):
    """构造一份结构合法的估值对象（caps/levels/zones 自洽），供 validator 规则测试。"""
    bear, base, bull = caps
    shares = 10.0
    lo, mid, hi = round(bear / shares, 2), round(base / shares, 2), round(bull / shares, 2)
    buy = max(round(mid * 0.7, 2), lo)   # 买点不低于 fairLow（作者纪律）
    snap = {"price": 10.0, "marketCap": 100.0, "bps": equity / shares, "epsTTM": np_ttm / shares,
            "netProfitTTM": np_ttm, "peTTM": 100.0 / max(np_ttm, 0.01), "pb": 100.0 / equity}
    if forward is not None:
        snap["forwardNetProfit"] = forward
    return {
        "code": "000001", "market": "sz", "symbol": "sz000001", "name": "测试", "dataTimestamp": "2027-01-01",
        "shares": shares, "snapshot": snap,
        "fairRange": {"low": lo, "high": hi, "text": f"{lo} ~ {hi} 元", "lowCap": bear, "highCap": bull},
        "buyLine": {"zone": buy, "watch": mid, "text": f"≤ {buy} 元", "watchText": f"≤ {mid} 元进入偏低区"},
        "midPoint": mid,
        "levels": {"fairLow": lo, "fairHigh": hi, "buyZone": buy, "watchLine": mid, "midPoint": mid},
        "zones": [{"min": 0, "max": buy, "label": "击球区", "tone": "green"},
                  {"min": buy, "max": mid, "label": "偏低区", "tone": "blue"},
                  {"min": mid, "max": hi, "label": "偏贵区", "tone": "amber"},
                  {"min": hi, "max": 9999, "label": "极端定价", "tone": "red"}],
        "traps": [{"k": "a", "fact": "b", "meaning": "c"}],
        "segments": [{"biz": "a", "fin": "b", "moat": "c", "anchor": "d"}],
        "scenarios": {"main": [{"name": "x", "bear": bear, "base": base, "bull": bull},
                               {"name": "归母口径加总", "bear": bear, "base": base, "bull": bull, "total": True}],
                      "cross": [{"name": "利润×PE 数量表", "bear": "10×", "base": "15×", "bull": "20×"}],
                      "bearCap": bear, "baseCap": base, "bullCap": bull},
        "peers": {"names": ["A", "B", "C"], "pe": [10, 12, 14], "pb": [1, 1.2, 1.4], "note": "", "bullets": []},
        "marketPricing": "模板", "triggers": [{"t": "1", "confirm": "a", "falsify": "b", "action": "c"},
                                             {"t": "2", "confirm": "a", "falsify": "b", "action": "c"}],
        "gaps": [{"item": "测试缺口", "impact": "无", "verify": "人工"}], "footer": "x",
        "valuationStatus": status, "playbook": playbook,
    }


def _recipe(caps, status="reliable", playbook="GENERAL", actionable=True, lenses=None, primary=None):
    return ValuationRecipe(playbook_id=playbook, class_id="C0_general", status=status,
                           scenario_caps={"bearCap": caps[0], "baseCap": caps[1], "bullCap": caps[2],
                                          "anchor_note": "t", "actionable_buy": actionable, "playbook": playbook},
                           actionable_buy=actionable, lenses=lenses or [],
                           primary_lens=primary or LensResult(id="general_baseline", label="通用盈利基线主透镜",
                                                              caps={"bearCap": caps[0], "baseCap": caps[1], "bullCap": caps[2]},
                                                              status=status))


def test_validator_exempts_legacy_cap_rules_when_recipe_caps_present():
    caps = (150.0, 200.0, 250.0)   # 微利公司：上沿 250 = 5×净资产 → 旧 profit_anchor_errors 会报 >3×净资产
    obj = _lens_obj(caps, np_ttm=0.1, equity=50.0)
    # 无 Recipe：旧规则照常生效
    r0 = Validator(method_class="C0_general").validate_json(obj, "000001")
    assert any("利润锚失效" in e for e in r0.errors), r0.errors
    # 有 Recipe caps：豁免旧规则，只保留结构一致性
    r1 = Validator(method_class="C0_general").validate_json(obj, "000001", recipe=_recipe(caps))
    assert r1.ok, r1.errors
    # Recipe caps 与对象不一致仍然要报（caps 权威）
    obj2 = _lens_obj((170.0, 200.0, 250.0), np_ttm=0.1, equity=50.0)   # bear 偏离 13% > 2% 容差
    r2 = Validator(method_class="C0_general").validate_json(obj2, "000001", recipe=_recipe(caps))
    assert any("Recipe caps" in e for e in r2.errors)


def test_validator_c2_and_cycle_pb_name_checks_downgrade_with_recipe():
    caps = (120.0, 160.0, 200.0)
    obj = _lens_obj(caps, cls="C2_high_debt", playbook="HIGH_DEBT", np_ttm=10.0)
    r0 = Validator(method_class="C2_high_debt").validate_json(obj, "000001")
    assert any("含债PE" in e for e in r0.errors)
    r1 = Validator(method_class="C2_high_debt").validate_json(obj, "000001", recipe=_recipe(caps, playbook="HIGH_DEBT"))
    assert r1.ok and any("含债PE" in w for w in r1.warnings)
    # CYCLE_PB：首锚为 PE 名称 → 有 Recipe 时降级为 warning
    obj2 = _lens_obj(caps, playbook="CYCLE_PB", np_ttm=10.0)
    rec2 = _recipe(caps, playbook="CYCLE_PB", primary=LensResult(id="cycle_pb", label="周期PB历史分位主透镜",
                                                                  caps={"bearCap": caps[0], "baseCap": caps[1], "bullCap": caps[2]}))
    r2 = Validator(method_class="C1_cycle_price").validate_json(obj2, "000001", recipe=rec2)
    assert r2.ok and any("CYCLE_PB" in w for w in r2.warnings)
    # 透镜行补全后首行为 PB 口径，warning 消失
    ensure_lens_cross_rows(obj2, rec2, "C1_cycle_price")
    assert "PB" in obj2["scenarios"]["cross"][0]["name"]
    r3 = Validator(method_class="C1_cycle_price").validate_json(obj2, "000001", recipe=rec2)
    assert r3.ok and not any("CYCLE_PB" in w for w in r3.warnings)


def test_observation_line_banned_word_not_firing_on_keguancha():
    pat = next(p for name, p in BANNED_PATTERNS if name == "观察线")
    assert pat.search("观察线 12 元")
    assert not pat.search("可观察线索：季度订单增速转正")
    assert not pat.search("可观察的催化")


def test_sanity_caps_drops_absurd_magnitude():
    prof = build_profile(_raw(mcap=100.0, equity=50.0))
    gaps: list = []
    ok = _sanity_caps({"bearCap": 60, "baseCap": 90, "bullCap": 120}, prof, gaps)
    assert ok and not gaps
    bad = _sanity_caps({"bearCap": 4000, "baseCap": 5000, "bullCap": 6000}, prof, gaps)
    assert bad is None and gaps and "按风控纪律不预测目标市值" in gaps[-1]
    low = _sanity_caps({"bearCap": 1, "baseCap": 2, "bullCap": 3}, prof, [])
    assert low is None
    # build_recipe 层：命中门禁 → insufficient_anchor 且无 caps
    rec = build_recipe(prof, "GENERAL", raw_data=_raw(mcap=100.0, equity=50.0, np_ttm=1.0))
    assert rec.status == "reliable"
    prof_big = build_profile(_raw(mcap=100.0, equity=50.0, np_ttm=400.0))   # 利润 400 亿 vs 市值 100 亿：量级不一致
    rec2 = build_recipe(prof_big, "GENERAL", raw_data=_raw(mcap=100.0, equity=50.0, np_ttm=400.0))
    assert rec2.status == "insufficient_anchor" and rec2.scenario_caps is None and not rec2.actionable_buy


def test_clamp_width_geometric_symmetry():
    gaps: list = []
    caps = _clamp_width({"bearCap": 10.0, "baseCap": 100.0, "bullCap": 1000.0}, 3.0, gaps)
    assert abs(caps["bullCap"] / caps["bearCap"] - 3.0) < 0.05
    assert abs(caps["bearCap"] - 100 / 3 ** 0.5) < 0.05 and abs(caps["bullCap"] - 100 * 3 ** 0.5) < 0.05
    assert gaps and "几何对称" in gaps[0]
    keep = _clamp_width({"bearCap": 80.0, "baseCap": 100.0, "bullCap": 120.0}, 3.0, [])
    assert keep == {"bearCap": 80.0, "baseCap": 100.0, "bullCap": 120.0}


def test_sotp_requires_segment_profit_magnitude_consistency():
    raw = _raw(code="000026", name="飞亚达", np_ttm=3.5, segments=[
        {"name": "表业", "revenue_pct": 70, "gross_margin": 40}, {"name": "名表零售", "revenue_pct": 30, "gross_margin": 20}])
    prof = build_profile(raw)
    # 搜索分部利润 150 亿 vs TTM 净利 3.5 亿：量级不一致 → 不给 caps
    rec = build_recipe(prof, "SOTP", raw_data=raw, evidence=_ev([{"field": "op.segment_profit", "value": 150, "unit": "亿元"}]))
    assert rec.scenario_caps is None and rec.status in ("reference_only", "insufficient_anchor")
    assert any("量级不一致" in g for g in rec.gaps)
    # 量级一致（3 亿 vs 3.5 亿）→ reference_only caps
    rec2 = build_recipe(prof, "SOTP", raw_data=raw, evidence=_ev([{"field": "op.segment_profit", "value": 3.0, "unit": "亿元"}]))
    assert rec2.status == "reference_only" and rec2.scenario_caps and not rec2.actionable_buy
    assert abs(rec2.scenario_caps["baseCap"] - 45.0) < 0.01


def test_high_debt_recipe_is_diagnostic_not_ev_caps():
    raw = _raw(code="000002", name="万科A", np_ttm=100.0, equity=1500.0, debt_ratio=75.0, total_liab=4500.0,
               balance=[{"debt_ratio": 75.0, "total_liabilities": 4500.0, "parent_equity": 1500.0,
                         "short_loan": 600.0, "long_loan": 2000.0, "monetary_funds": 500.0, "contract_liab": 2500.0}])
    prof = build_profile(raw)
    rec = build_recipe(prof, "HIGH_DEBT", raw_data=raw, classification={"company_class": "C2_high_debt"})
    assert "true_pe_total" in rec.kpis and "equity_if_true_pe_10_15" in rec.kpis
    assert "诊断" in rec.kpis["equity_if_true_pe_10_15"]["note"]
    # caps 来自利润×保守PE（8/12/16），不是 EV−净负债
    assert abs(rec.scenario_caps["baseCap"] - 100.0 * 12.0) < 0.01
    assert rec.primary_lens.id == "profit_baseline" and any(l.id == "high_debt_ev" for l in rec.lenses)
    ev_lens = next(l for l in rec.lenses if l.id == "high_debt_ev")
    assert ev_lens.caps is None


def test_contract_mfg_keeps_reliable_but_adds_debt_lens_when_fcf_negative():
    raw = _raw(code="002475", name="立讯精密", np_ttm=70.0, mcap=2000.0, equity=500.0, debt_ratio=70.0,
               total_liab=1000.0, cashflow=[{"fcf": -120.0}],
               balance=[{"debt_ratio": 70.0, "total_liabilities": 1000.0, "parent_equity": 500.0,
                         "short_loan": 500.0, "long_loan": 400.0}])
    prof = build_profile(raw)
    rec = build_recipe(prof, "CONTRACT_MFG", raw_data=raw, classification={"company_class": "C0_general"})
    assert rec.status == "reliable" and rec.actionable_buy
    assert any(l.id == "high_debt_ev" for l in rec.lenses) and any("FCF为负" in g for g in rec.gaps)


def test_buy_discount_single_source_07():
    d = {"shares": 10.0, "scenarios": {"baseCap": 100.0}, "fairRange": {"low": 5.0, "high": 20.0},
         "levels": {"fairLow": 5.0, "fairHigh": 20.0, "buyZone": 9.0, "watchLine": 10.0, "midPoint": 10.0},
         "midPoint": 10.0, "buyLine": {"zone": 9.0, "watch": 10.0}, "zones": [{"min": 0, "max": 9}, {"min": 9, "max": 10},
                                                                              {"min": 10, "max": 20}, {"min": 20, "max": 9999}]}
    for cls in ("C0_general", "C4_dividend_stable", "C8_bank", "C6_sotp_mixed", "C1_cycle_price"):
        dd = {k: (dict(v) if isinstance(v, dict) else ([dict(z) for z in v] if isinstance(v, list) else v)) for k, v in d.items()}
        dd["levels"] = dict(d["levels"]); dd["buyLine"] = dict(d["buyLine"])
        apply_author_buy_levels(dd, cls)
        assert dd["levels"]["buyZone"] == 7.0, cls
    from valuation_expert.fix_consistency import fix
    dd = {k: (dict(v) if isinstance(v, dict) else ([dict(z) for z in v] if isinstance(v, list) else v)) for k, v in d.items()}
    dd["levels"] = dict(d["levels"]); dd["buyLine"] = dict(d["buyLine"])
    fix(dd, "C4_dividend_stable")
    assert dd["levels"]["buyZone"] == 7.0


def test_peer_medians_shared_function():
    peers = [{"name": "A", "pe_ttm": 10}, {"name": "B", "pe_ttm": 20}, {"name": "C", "pe_ttm": 999},
             {"name": "D", "pe_ttm": -5}, {"name": "ME", "pe_ttm": 3}]
    pm = compute_peer_medians(peers, exclude_name="ME")
    assert pm == {"pe": 15.0, "pb": None, "n": 2}


def test_frontends_handle_non_actionable_contract():
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    scan = (root / "assets" / "scan.html").read_text(encoding="utf-8")
    gz = (root / "assets" / "guzhi.html").read_text(encoding="utf-8")
    for s in (scan, gz):
        assert 'actionableBuy === false' in s and "insufficient_anchor" in s and ".grey" in s
    assert '"参考下沿以下"' in scan and '"信息不足"' in scan and "PB_LABEL" in scan
    assert "参考下沿以下（非买点）" in gz and "valuationStatus: d.valuationStatus" in gz
    # 四档标签契约仍然保留
    assert '"击球区", "偏低区", "偏贵区", "极端定价"' in scan
    api = (root / "scripts" / "gen_api_json.py").read_text(encoding="utf-8")
    assert 'status == "insufficient_anchor"' in api
    oi = (root / "valuation_expert" / "output_manager.py").read_text(encoding="utf-8")
    assert '"valuationStatus": obj.get("valuationStatus")' in oi and '"actionableBuy"' in oi


def test_estimate_evidence_only_yields_reference_only():
    raw = _raw(code="603629", name="利通电子", np_ttm=5.0, mcap=300.0)
    prof = build_profile(raw)
    ev_off = _ev([{"field": "op.capacity", "value": 3.3, "unit": "万P", "quality": "official"},
                  {"field": "op.unit_profit", "value": 3.34, "unit": "万元/P/年", "quality": "official"}])
    rec = build_recipe(prof, "CAPACITY_UNIT", raw_data=raw, evidence=ev_off)
    assert rec.status == "reliable" and rec.scenario_caps
    ev_est = _ev([{"field": "op.capacity", "value": 3.3, "unit": "万P", "quality": "estimate"},
                  {"field": "op.unit_profit", "value": 3.34, "unit": "万元/P/年", "quality": "estimate"}])
    rec2 = build_recipe(prof, "CAPACITY_UNIT", raw_data=raw, evidence=ev_est)
    assert rec2.scenario_caps and rec2.status == "reference_only" and not rec2.actionable_buy
    assert any("公开推算/代理量" in g for g in rec2.gaps)


def test_apply_caps_normalizes_pseudo_sotp_for_whole_company_playbook():
    from valuation_expert.recipes import apply_caps_to_data
    data = {"shares": 10.0, "scenarios": {"main": [
        {"name": "消费电子", "bear": 100, "base": 120, "bull": 150},
        {"name": "通信互联", "bear": 50, "base": 60, "bull": 75},
        {"name": "归母口径加总", "bear": 150, "base": 180, "bull": 225, "total": True}]},
        "levels": {}, "buyLine": {}, "fairRange": {}, "zones": []}
    apply_caps_to_data(data, {"bearCap": 1813.85, "baseCap": 2176.62, "bullCap": 2720.77, "playbook": "CONTRACT_MFG",
                              "actionable_buy": True})
    rows = data["scenarios"]["main"]
    assert len(rows) == 2 and rows[0]["name"].startswith("整体口径") and rows[1].get("total") is True
    assert rows[0]["base"] == 2176.62
    # SOTP 仍保留多分部行并等比缩放
    data2 = {"shares": 10.0, "scenarios": {"main": [
        {"name": "A", "bear": 60, "base": 70, "bull": 90}, {"name": "B", "bear": 40, "base": 50, "bull": 60},
        {"name": "归母口径加总", "bear": 100, "base": 120, "bull": 150, "total": True}]},
        "levels": {}, "buyLine": {}, "fairRange": {}, "zones": []}
    apply_caps_to_data(data2, {"bearCap": 120, "baseCap": 150, "bullCap": 200, "playbook": "SOTP", "actionable_buy": False})
    rows2 = data2["scenarios"]["main"]
    assert len(rows2) == 3 and abs(rows2[0]["base"] + rows2[1]["base"] - 150) < 0.02
