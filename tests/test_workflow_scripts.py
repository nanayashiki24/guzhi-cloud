import json
import sys
from pathlib import Path

from sc_helpers import make_stock_js

import scripts.cf_upload as cf
import scripts.daily_diff as dd
import scripts.finalize_site as fs
import scripts.gen_api_json as ga


def test_cf_upload_whitelist(tmp_path, monkeypatch):
    (tmp_path / "data" / "api" / "v1" / "stocks").mkdir(parents=True)
    (tmp_path / "api" / "v1" / "stocks").mkdir(parents=True)
    (tmp_path / "runs").mkdir()
    for rel in ["guzhi.html", "index.html", "_headers", "data/000001.js",
                "data/manifest.js", "data/scan-index.js", "api/guzhi.json",
                "api/v1/guzhi.json", "api/v1/schema.json",
                "api/v1/stocks/000001.json"]:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
    for rel in ["runs/run.json", "audit_report.json", "retry_codes.txt",
                "data/_gen_scan_index.js", "data/notastock.js", "quality_report.json"]:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
    monkeypatch.setattr(cf, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(cf, "PROJECT_ROOT", tmp_path)  # 避免读取本地 ignored .env
    monkeypatch.delenv("GUZHI_API_PREFIX", raising=False)
    # 未配置前缀时不上传 API（安全默认）
    rels_no_api = {f["rel"] for f in cf.collect()}
    assert "guzhi.html" in rels_no_api and "data/000001.js" in rels_no_api
    assert not any(r.endswith(".json") for r in rels_no_api)
    # 配置 Secret 前缀后，API 映射到不公开前缀，而不是固定的 api/
    monkeypatch.setenv("GUZHI_API_PREFIX", "s3cr3t")
    rels = {f["rel"] for f in cf.collect()}
    assert "guzhi.html" in rels and "data/000001.js" in rels
    assert "s3cr3t/v1/guzhi.json" in rels
    assert "s3cr3t/v1/stocks/000001.json" in rels
    assert not any(r.startswith("api/") for r in rels)
    assert "runs/run.json" not in rels
    assert "audit_report.json" not in rels
    assert "retry_codes.txt" not in rels


def test_cf_upload_refuses_empty_stock_data(tmp_path, monkeypatch):
    (tmp_path / "guzhi.html").write_text("html", encoding="utf-8")
    monkeypatch.setattr(cf, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(cf, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("GUZHI_API_PREFIX", raising=False)
    assert cf.deploy("guzhi-cloud", False) == 1


def test_merge_prune_and_retry_filter(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, "load_pool_codes", lambda: {"000001", "600519"})
    out = tmp_path / "out"
    (out / "data").mkdir(parents=True)
    (out / "data" / "000001.js").write_text(make_stock_js("000001", "甲"), encoding="utf-8")
    (out / "data" / "000002.js").write_text(make_stock_js("000002", "乙"), encoding="utf-8")
    art = tmp_path / "art"
    (art / "data").mkdir(parents=True)
    (art / "data" / "000001.js").write_text(make_stock_js("000001", "甲2"), encoding="utf-8")
    (art / "data" / "000003.js").write_text("window.GUZHI = {};", encoding="utf-8")
    assert fs.merge_artifacts(art, out) == 1
    assert fs.prune_to_pool(out) == 1
    assert not (out / "data" / "000002.js").exists()

    monkeypatch.setattr(fs, "load_pool_codes", lambda: {"000001", "000002", "600519"})
    (out / "retry_codes.txt").write_text("600519\n000002\n999999\n", encoding="utf-8")
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "run1.json").write_text(json.dumps({
        "targetCodes": ["000001", "000002"],
        "completedCodes": ["000001"],
        "failedCodes": ["000002"],
        "status": "partial",
    }), encoding="utf-8")
    n = fs.update_retry_codes(out, tmp_path / "noartifacts")
    assert n == 2
    lines = set((out / "retry_codes.txt").read_text(encoding="utf-8").split())
    assert lines == {"000002", "600519"}
    assert (out / "runs" / "run1.json").exists() is False


def test_daily_diff_corrupt_and_pool_filter(tmp_path, monkeypatch):
    out = tmp_path / "out"
    data = out / "data"
    data.mkdir(parents=True)
    (data / "000001.js").write_text(make_stock_js("000001", "甲"), encoding="utf-8")
    (data / "000002.js").write_text("broken", encoding="utf-8")
    (out / "retry_codes.txt").write_text("000004\n000002\n", encoding="utf-8")
    monkeypatch.setenv("GUZHI_OUTPUT_DIR", str(out))
    monkeypatch.setattr(dd, "load_pool", lambda: ["000001", "000002", "600519"])
    out_file = tmp_path / "diff.txt"
    monkeypatch.setattr(sys, "argv", ["daily_diff.py", "--out", str(out_file), "--stale-days", "0"])
    assert dd.main() == 0
    codes = [x for x in out_file.read_text(encoding="utf-8").splitlines() if x]
    assert "000002" in codes and "600519" in codes
    assert "000004" not in codes and "000001" not in codes


def test_gen_api_zone_boundary_and_metadata(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    js = make_stock_js("000001", "甲")
    js = js.replace('"price": 10.0', '"price": 10.0')
    (data / "000001.js").write_text(js, encoding="utf-8")
    dest = ga.generate(dest=tmp_path / "api" / "v1" / "guzhi.json", out_dir=tmp_path)
    payload = json.loads(Path(dest).read_text(encoding="utf-8"))
    item = payload["items"]["000001"]
    # 边界 10.0 归属下一档（偏低区->偏贵区），与 [min,max) 规则一致
    assert item["zoneOfPrice"] == "偏贵区"
    assert payload["dataAsOf"] == "2026-12-24"


def test_daily_diff_merges_changed_codes_and_filters_pool(tmp_path, monkeypatch):
    out = tmp_path / "out"
    data = out / "data"
    data.mkdir(parents=True)
    (data / "000001.js").write_text(make_stock_js("000001", "甲"), encoding="utf-8")
    (out / "changed_codes.txt").write_text("000001\n000099\n000002\n", encoding="utf-8")
    monkeypatch.setenv("GUZHI_OUTPUT_DIR", str(out))
    monkeypatch.setattr(dd, "load_pool", lambda: ["000001", "000002"])
    out_file = tmp_path / "diff.txt"
    monkeypatch.setattr(sys, "argv", ["daily_diff.py", "--out", str(out_file),
                                      "--stale-days", "0",
                                      "--extra-codes", str(out / "changed_codes.txt")])
    assert dd.main() == 0
    codes = [x for x in out_file.read_text(encoding="utf-8").splitlines() if x]
    # 000001 有产出且数据变化 -> 纳入；000002 无产出 -> 作为缺失纳入但不算 changed；
    # 000099 不在固定池 -> 被过滤
    assert "000001" in codes and "000002" in codes and "000099" not in codes


def test_workflow_action_pins_are_full_and_consistent():
    """所有工作流里同名 action 必须固定为同一个 40 位提交号（防止手改工作流时抄错版本号）"""
    import re
    wf = Path(__file__).resolve().parent.parent / ".github" / "workflows"
    pins = {}
    for f in sorted(wf.glob("*.yml")):
        for name, sha in re.findall(r"uses:\s+(actions/[a-z-]+(?:/[a-z-]+)?)@([0-9A-Za-z]+)",
                                    f.read_text(encoding="utf-8")):
            assert re.fullmatch(r"[0-9a-f]{40}", sha), (f.name, name, sha)
            assert pins.setdefault(name, sha) == sha, (f.name, name, sha, pins[name])
