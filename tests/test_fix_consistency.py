from valuation_expert.fix_consistency import fix


def _sample():
    return {
        "shares": 10.0,
        "scenarios": {"bearCap": 50.0, "baseCap": 100.0, "bullCap": 150.0},
        "levels": {"fairLow": 5.0, "fairHigh": 15.0, "buyZone": 8.0,
                   "watchLine": 10.0, "midPoint": 10.0},
        "midPoint": 10.0,
        "fairRange": {"low": 5.0, "high": 15.0},
        "buyLine": {"zone": 8.0, "watch": 10.0},
        "zones": [
            {"min": 0, "max": 8, "label": "击球区", "tone": "green"},
            {"min": 8, "max": 10, "label": "偏低区", "tone": "blue"},
            {"min": 10, "max": 15, "label": "偏贵区", "tone": "amber"},
            {"min": 15, "max": 9999, "label": "极端定价", "tone": "red"},
        ],
    }


def test_fix_accepts_company_class_like_batch_runner_calls_it():
    # batch_runner 以 fix(valuation_data, company_class) 调用；旧签名只有一个参数，
    # 每次触发都会抛 TypeError 并被吞成"确定性矫正失败（维持原判定）"
    high_unc = _sample()
    changed, log = fix(high_unc, "C1_cycle_price")
    assert changed is True
    assert high_unc["levels"]["buyZone"] == 7.0        # base 10 × 0.7
    assert high_unc["levels"]["watchLine"] == 10.0
    assert high_unc["zones"][0]["max"] == 7.0 and high_unc["zones"][1]["min"] == 7.0

    normal = _sample()
    fix(normal)                                        # 不传分类：统一按案例口径 0.7，不报错
    assert normal["levels"]["buyZone"] == 7.0
    custom = _sample()
    fix(custom, "C0_general", buy_discount=0.75)       # 显式折扣优先
    assert custom["levels"]["buyZone"] == 7.5


def test_fix_does_not_crash_without_shares():
    d = _sample()
    d["shares"] = None
    changed, log = fix(d, "C1_cycle_price")            # 无股本时不走作者买点分支，也不应抛异常
    assert isinstance(changed, bool)
