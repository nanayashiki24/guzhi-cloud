from valuation_expert.industry_peers import biz_sim, peers_for


def test_002307_prefers_road_bridge_peers():
    codes = peers_for("002307", market_cap=40.56)
    assert len(codes) == 5
    # 浙江交科/四川路桥/山东路桥/龙建股份均为路桥/公路施工，浦东建设为市政基建
    road = {"002061", "600039", "600853", "000498"}
    assert len(road & set(codes)) >= 3
    assert "002061" in codes and "600039" in codes
    # 不应被纯房建/园林类样本挤占
    assert "605303" not in codes and "000090" not in codes


def test_605358_mixes_wafer_and_power_semiconductor_peers():
    codes = peers_for("605358", market_cap=237.5)
    assert len(codes) == 5
    assert "003026" in codes  # 中晶科技：硅片+功率芯片
    power = {"300373", "300623", "605111", "600171"}
    assert len(power & set(codes)) >= 3  # 扬杰/捷捷/新洁能/上海贝岭
    assert "301611" not in codes  # 先进陶瓷零部件不是核心可比


def test_600519_keeps_major_liquor_peers_not_unknown_small_caps():
    codes = peers_for("600519", market_cap=19145)
    assert len(codes) == 5
    assert {"000858", "000568", "002304"}.issubset(set(codes))
    assert "000995" not in codes  # 缺数据的小酒企不应仅凭概念标签挤入


def test_biz_sim_uses_business_specificity():
    assert biz_sim("002307", "000498") > biz_sim("002307", "000090")
    assert biz_sim("605358", "003026") > biz_sim("605358", "301611")
