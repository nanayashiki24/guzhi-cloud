from valuation_expert.validator import c6_pb_floor_errors


def _obj(bear=5.7, base=14.9, bull=31.4, bps=2.069, eps=0.0462, shares=12.617):
    return {"shares": shares, "snapshot": {"bps": bps, "epsTTM": eps},
            "scenarios": {"bearCap": bear, "baseCap": base, "bullCap": bull}}


def test_c6_pb_floor_flags_002261_style_range():
    # 002261 拓维信息：SOTP 区间 5.7~31.4 亿 = 0.22~0.95×PB，低于 1×PB 交叉锚 26.1 亿
    errs = c6_pb_floor_errors(_obj())
    assert len(errs) == 1 and "0.5×归母净资产" in errs[0] and "13.1亿" in errs[0]


def test_c6_pb_floor_passes_after_cross_anchor_compromise():
    # 与 PB 交叉锚折中后：下沿 0.5×PB=13.05 亿，上沿不动，中枢在两者之间
    assert c6_pb_floor_errors(_obj(bear=13.05, base=15.2, bull=31.4)) == []


def test_c6_pb_floor_flags_range_entirely_below_book():
    errs = c6_pb_floor_errors(_obj(bear=13.05, base=14.0, bull=18.0))
    assert len(errs) == 1 and "0.8×归母净资产" in errs[0]


def test_c6_pb_floor_skips_loss_making_companies():
    # 亏损公司按困境/净资产折扣与危机情景处理，不适用盈利公司的 PB 下沿护栏
    assert c6_pb_floor_errors(_obj(eps=-0.5)) == []
    assert c6_pb_floor_errors(_obj(eps=0.0)) == []
    assert c6_pb_floor_errors({"shares": 10.0, "scenarios": {"bearCap": 1.0}}) == []
