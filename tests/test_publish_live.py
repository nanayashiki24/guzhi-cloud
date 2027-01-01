import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from sc_helpers import make_stock_js

import scripts.finalize_site as fs
import scripts.publish_live as pl
import scripts.site_state as ss

ENDPOINTS = '{"quote_primary_host": "", "live_quote_secondary_base": ""}'


class FakeLive:
    """本地假线上站点：/data/manifest.js 与 /data/{code}.js"""

    def __init__(self, codes=()):
        self.files = {c: make_stock_js(code=c, name=f"线上{c}") for c in codes}
        self.manifest_status = 200
        self.manifest_html = False   # 模拟 Pages 用 index.html 兜底
        self.fail_codes = set()      # 这些代码返回 HTML 兜底页而不是数据
        self.server = None
        self.base = ""

    def _handler(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            def _send(self, status, body):
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                path = self.path.split("?")[0]
                if path == "/data/manifest.js":
                    if outer.manifest_status != 200:
                        return self._send(outer.manifest_status, "err")
                    if outer.manifest_html:
                        return self._send(200, "<html>index</html>")
                    items = [{"code": c} for c in sorted(outer.files)]
                    return self._send(200, "window.GUZHI_LIST = " + json.dumps(items) + ";\n")
                if path.startswith("/data/") and path.endswith(".js"):
                    code = path[len("/data/"):-3]
                    if code in outer.fail_codes:
                        return self._send(200, "<html>fallback</html>")
                    if code in outer.files:
                        return self._send(200, outer.files[code])
                    return self._send(200, "<html>fallback</html>")
                return self._send(404, "not found")

            def log_message(self, *args):
                pass

        return H

    def start(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        return self.base

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


class _FakeDeployProcess:
    def __init__(self, calls, cmd, env=None, **kwargs):
        calls.append({"cmd": cmd, "env": dict(env or {})})
        self.returncode = 0

    def communicate(self, timeout=None):
        return "[deploy] project=guzhi-cloud 3 个文件\n[deploy] ✅ 完成", None

    def poll(self):
        return self.returncode


def _fake_deploy(monkeypatch):
    calls = []
    monkeypatch.setattr(pl.subprocess, "Popen", lambda cmd, **kw: _FakeDeployProcess(calls, cmd, **kw))
    return calls


def _write_watch(watch, code, **kw):
    d = watch / "data"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{code}.js").write_text(make_stock_js(code=code, **kw), encoding="utf-8")


def _manifest_codes(site):
    text = (site / "data" / "manifest.js").read_text(encoding="utf-8")
    return sorted(x["code"] for x in json.loads(text.split("=", 1)[1].rstrip().rstrip(";")))


def test_probe_live_manifest_states(tmp_path):
    live = FakeLive(["000001", "600519"])
    live.start()
    try:
        assert ss.probe_live_manifest(live.base) == (True, ["000001", "600519"])
        live.files.clear()
        assert ss.probe_live_manifest(live.base) == (True, [])
        live.manifest_html = True
        # Pages 没有 404.html 时返回 index.html（HTTP 200）：视为线上无数据，可以发布
        assert ss.probe_live_manifest(live.base) == (True, [])
        live.manifest_html = False
        live.manifest_status = 500
        assert ss.probe_live_manifest(live.base) == (False, [])
        live.manifest_status = 404
        assert ss.probe_live_manifest(live.base) == (True, [])
    finally:
        live.stop()
    # 端口不通：无法确认线上状态
    assert ss.probe_live_manifest(live.base)[0] is False
    assert ss.probe_live_manifest("") == (False, [])


def test_publish_merges_live_and_new_then_deploys(tmp_path, monkeypatch):
    live = FakeLive(["000001", "600519"])
    live.start()
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-token")
    monkeypatch.setenv("GUZHI_ENDPOINTS_JSON", ENDPOINTS)
    calls = _fake_deploy(monkeypatch)
    watch, site = tmp_path / "watch", tmp_path / "site"
    try:
        # 000001 线上已有（本地是新版本）；300750 线上没有；000002 是坏文件
        _write_watch(watch, "000001", name="新000001", price=12.0)
        _write_watch(watch, "300750")
        (watch / "data" / "000002.js").write_text("window.GUZHI = broken", encoding="utf-8")
        (watch / "data" / "manifest.js").write_text("window.GUZHI_LIST = [];", encoding="utf-8")

        pub = pl.LivePublisher(watch, site, "guzhi-cloud", live.base, poll=1)
        assert pub.publish_once() is True

        assert _manifest_codes(site) == ["000001", "300750", "600519"]
        assert "新000001" in (site / "data" / "000001.js").read_text(encoding="utf-8")
        assert "线上600519" in (site / "data" / "600519.js").read_text(encoding="utf-8")
        assert not (site / "data" / "000002.js").exists()

        summary = json.loads((site / "api" / "v1" / "guzhi.json").read_text(encoding="utf-8"))
        assert summary["count"] == 3
        assert summary["items"]["000001"]["name"] == "新000001"
        assert summary["items"]["600519"]["name"] == "线上600519"
        # 回填的线上标的也要有单股 JSON，否则部署后 API 会缺只
        for c in ("000001", "300750", "600519"):
            assert json.loads((site / "api" / "v1" / "stocks" / f"{c}.json").read_text(encoding="utf-8"))["code"] == c
        assert (site / "api" / "guzhi.json").exists()
        assert (site / "api" / "v1" / "schema.json").exists()

        assert len(calls) == 1
        assert calls[0]["env"]["GUZHI_OUTPUT_DIR"] == str(site)
        assert "--project" in calls[0]["cmd"] and "guzhi-cloud" in calls[0]["cmd"]
        assert "--force" not in calls[0]["cmd"]

        # 没有新产出：不部署
        assert pub.publish_once() is True
        assert len(calls) == 1

        # 产出被改写（重试后重跑）：重新发布
        _write_watch(watch, "300750", price=20.0)
        assert pub.publish_once() is True
        assert len(calls) == 2
        assert json.loads((site / "api" / "v1" / "stocks" / "300750.json").read_text(encoding="utf-8"))["snapshot"]["price"] == 20.0
        assert pub.deploys == 2

        # 分片末尾的 --once 兜底是另一个进程：靠发布目录里的状态文件识别"已发布"，不重复部署
        again = pl.LivePublisher(watch, site, "guzhi-cloud", live.base)
        assert again.pending() == {}
        assert again.publish_once() is True
        assert len(calls) == 2
    finally:
        live.stop()


def test_run_loop_publishes_each_new_stock_and_stops_on_until_file(tmp_path, monkeypatch):
    live = FakeLive(["600519"])
    live.start()
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-token")
    monkeypatch.setenv("GUZHI_ENDPOINTS_JSON", ENDPOINTS)
    calls = _fake_deploy(monkeypatch)
    watch, site = tmp_path / "watch", tmp_path / "site"
    fin, done = tmp_path / "shard_finished", tmp_path / "publish_done"
    pub = pl.LivePublisher(watch, site, "guzhi-cloud", live.base, poll=0.05, min_gap=0)
    result = {}
    t = threading.Thread(target=lambda: result.update(rc=pub.run(fin, done, max_minutes=1)), daemon=True)
    t.start()
    try:
        time.sleep(0.3)
        assert calls == []                      # 还没有产出：不部署
        _write_watch(watch, "000001")
        for _ in range(200):                    # 跑成功一只 → 很快发布一只
            if calls:
                break
            time.sleep(0.05)
        assert len(calls) == 1
        _write_watch(watch, "300750")
        # 轮询等待而非固定 sleep(0.3)：Windows 冷启动偶发 >0.3s 导致 flaky
        for _ in range(200):
            if len(calls) >= 2:
                break
            time.sleep(0.05)
        assert len(calls) == 2
        fin.touch()                             # 估值结束：做完当前发布后退出并写 done-file
        t.join(timeout=30)
        assert not t.is_alive() and result["rc"] == 0 and done.exists()
        assert _manifest_codes(site) == ["000001", "300750", "600519"]
    finally:
        fin.touch()
        t.join(timeout=30)
        live.stop()


def test_terminate_stops_running_deploy_child(tmp_path):
    pub = pl.LivePublisher(tmp_path / "watch", tmp_path / "site", "guzhi-cloud", "http://127.0.0.1:9")
    pub._child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    pub.terminate()
    assert pub._child.poll() is not None


def test_publish_skips_when_live_unreadable(tmp_path, monkeypatch):
    live = FakeLive(["600519"])
    live.manifest_status = 503
    live.start()
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-token")
    calls = _fake_deploy(monkeypatch)
    watch, site = tmp_path / "watch", tmp_path / "site"
    _write_watch(watch, "000001")
    try:
        pub = pl.LivePublisher(watch, site, "guzhi-cloud", live.base)
        # 线上状态读不到时绝不部署，否则会把站点覆盖成只有本分片
        assert pub.publish_once() is False
    finally:
        live.stop()
    assert calls == []
    assert not (site / "data" / "000001.js").exists()


def test_publish_skips_when_backfill_incomplete(tmp_path, monkeypatch):
    live = FakeLive(["000001", "600519"])
    live.fail_codes.add("600519")
    live.start()
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-token")
    monkeypatch.setenv("GUZHI_ENDPOINTS_JSON", ENDPOINTS)
    calls = _fake_deploy(monkeypatch)
    watch, site = tmp_path / "watch", tmp_path / "site"
    _write_watch(watch, "300750")
    try:
        pub = pl.LivePublisher(watch, site, "guzhi-cloud", live.base)
        assert pub.publish_once() is False
    finally:
        live.stop()
    assert calls == []


def test_deploy_refuses_to_shrink_site(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-token")
    calls = _fake_deploy(monkeypatch)
    pub = pl.LivePublisher(tmp_path / "watch", tmp_path / "site", "guzhi-cloud", "http://127.0.0.1:9")
    pub.live_codes = ["000001"]
    assert pub._deploy() is False
    assert calls == []
    # 没有部署凭据也不部署
    pub.live_codes = []
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN")
    assert pub._deploy() is False
    assert calls == []


def _run_finalize(monkeypatch, tmp_path, argv):
    out = tmp_path / "out"
    (out / "data").mkdir(parents=True)
    monkeypatch.setattr(fs, "_output_dir", lambda: out)
    monkeypatch.setattr(fs, "load_pool_codes", lambda: {"000001", "600519"})
    monkeypatch.setattr(fs, "backfill_from_live", lambda base, od, codes: (0, 0))
    monkeypatch.setenv("GUZHI_ENDPOINTS_JSON", ENDPOINTS)
    monkeypatch.setattr(sys, "argv", ["finalize_site.py", *argv])
    return out


def test_only_if_new_skips_when_live_already_has_artifacts(tmp_path, monkeypatch):
    art = tmp_path / "artifacts" / "shard-0"
    (art / "data").mkdir(parents=True)
    (art / "data" / "000001.js").write_text(make_stock_js(code="000001"), encoding="utf-8")
    monkeypatch.setattr(fs, "probe_live_manifest", lambda base: (True, ["000001", "600519"]))
    calls = []

    def _no_deploy(*a, **k):
        calls.append(a)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(fs.subprocess, "run", _no_deploy)
    out = _run_finalize(monkeypatch, tmp_path,
                        ["--artifacts", str(tmp_path / "artifacts"), "--only-if-new",
                         "--deploy", "--prune-to-pool", "--project", "guzhi-cloud"])
    assert fs.main() == 0
    assert calls == []


def test_only_if_new_syncs_new_codes_and_drops_stale_cache(tmp_path, monkeypatch):
    art = tmp_path / "artifacts" / "shard-7"
    (art / "data").mkdir(parents=True)
    (art / "data" / "000001.js").write_text(make_stock_js(code="000001"), encoding="utf-8")
    monkeypatch.setattr(fs, "probe_live_manifest", lambda base: (True, ["600519"]))
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-token")
    calls = []

    def _deploy(cmd, **k):
        calls.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(fs.subprocess, "run", _deploy)
    argv = ["--artifacts", str(tmp_path / "artifacts"), "--only-if-new",
            "--deploy", "--prune-to-pool", "--project", "guzhi-cloud"]
    out = _run_finalize(monkeypatch, tmp_path, argv)
    # 模拟比线上旧的缓存：300750 既不在分片产物里，也不在线上，不能被带上线
    stale = out / "data" / "300750.js"
    stale.write_text(make_stock_js(code="300750"), encoding="utf-8")
    assert fs.main() == 0
    assert len(calls) == 1
    assert calls[0][calls[0].index("--project") + 1] == "guzhi-cloud"
    assert "--force" not in calls[0]
    assert (out / "data" / "000001.js").exists()
    assert not stale.exists()


def test_only_if_new_skips_when_live_unreadable(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, "probe_live_manifest", lambda base: (False, []))
    calls = []
    monkeypatch.setattr(fs.subprocess, "run", lambda *a, **k: calls.append(a))
    _run_finalize(monkeypatch, tmp_path,
                  ["--artifacts", str(tmp_path / "none"), "--only-if-new",
                   "--deploy", "--prune-to-pool", "--project", "guzhi-cloud"])
    assert fs.main() == 0
    assert calls == []
