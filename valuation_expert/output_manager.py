"""输出管理器

负责：
- 生成 data/{code}.js 文件
- 管理 manifest.js（标的清单）
- 生成 scan-index.js（市场扫描索引）
- 复制 HTML 模板到输出目录
"""

import json
import re
import shutil
import logging
from pathlib import Path
from datetime import datetime
from typing import Optional

from .utils import normalize_code, market_of, now_iso_local, atomic_write_text

logger = logging.getLogger(__name__)

import threading
_manifest_lock = threading.Lock()

# HTML 模板文件列表
HTML_TEMPLATES = ["guzhi.html", "index.html", "scan.html"]
SCAN_GEN_SCRIPT = "_gen_scan_index.js"


class OutputManager:
    """估值输出管理器"""

    def __init__(self, output_dir: Path, assets_dir: Path):
        self.output_dir = Path(output_dir)
        self.assets_dir = Path(assets_dir)
        self.data_dir = self.output_dir / "data"
        self.runs_dir = self.output_dir / "runs"

        # 确保目录存在
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def copy_templates(self):
        """从 assets 复制 HTML 模板到输出目录"""
        for tpl in HTML_TEMPLATES:
            src = self.assets_dir / tpl
            if src.exists():
                dst = self.output_dir / tpl
                shutil.copy2(src, dst)
                logger.debug(f"复制模板: {src} -> {dst}")
            else:
                logger.warning(f"模板文件不存在: {src}")

        # 复制扫描索引生成器
        gen_src = self.assets_dir / SCAN_GEN_SCRIPT
        if gen_src.exists():
            shutil.copy2(gen_src, self.data_dir / SCAN_GEN_SCRIPT)

        # 复制 Cloudflare Pages 响应头配置（API CORS/缓存）
        hdr_src = self.assets_dir / "_headers"
        if hdr_src.exists():
            shutil.copy2(hdr_src, self.output_dir / "_headers")

        # 实时行情端点不在仓库保存：部署/预览时从本地 endpoints 配置注入到模板
        try:
            from . import endpoints as _ep
            host = _ep.get("quote_primary_host") or ""
            primary = (str(host).rstrip("/") + "/q=") if host else ""
            secondary = str(_ep.get("live_quote_secondary_base") or "")
            for tpl in HTML_TEMPLATES:
                dst = self.output_dir / tpl
                if not dst.exists():
                    continue
                txt = dst.read_text(encoding="utf-8")
                if "__GZ_LIVE_QUOTE_PRIMARY__" in txt or "__GZ_LIVE_QUOTE_SECONDARY__" in txt:
                    txt = txt.replace("__GZ_LIVE_QUOTE_PRIMARY__", primary)
                    txt = txt.replace("__GZ_LIVE_QUOTE_SECONDARY__", secondary)
                    dst.write_text(txt, encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"注入实时行情端点失败: {e}")

    def write_data_js(self, code: str, data: dict):
        """写入 data/{code}.js

        格式：
        window.GUZHI = window.GUZHI || {};
        window.GUZHI["{code}"] = { ...JSON... };
        """
        code = normalize_code(code)
        file_path = self.data_dir / f"{code}.js"

        # 用 JSON 序列化保证格式正确（双引号、无尾逗号）
        json_str = json.dumps(data, ensure_ascii=False, indent=2)

        content = (
            f'window.GUZHI = window.GUZHI || {{}};\n'
            f'window.GUZHI["{code}"] = {json_str};\n'
        )

        atomic_write_text(file_path, content)
        logger.info(f"写入数据文件: {file_path} ({len(content)} 字节)")
        return file_path

    def update_manifest(self, code: str, name: str = "", market: str = ""):
        """更新 manifest.js（追加/更新标的，按 code 去重）

        格式：
        window.GUZHI_LIST = [{"code":"601600","name":"中国铝业","market":"sh"}, ...];
        """
        code = normalize_code(code)
        if not market:
            market = market_of(code)

        manifest_path = self.data_dir / "manifest.js"

        # 并发写锁：5 线程并发读-改-写会互相覆盖丢更新（2026-08-27 实测 manifest 丢 2400+ 条根因）
        with _manifest_lock:
            return self._update_manifest_locked(code, name, market)

    def _update_manifest_locked(self, code: str, name: str, market: str):
        manifest_path = self.data_dir / "manifest.js"

        # 读取现有 manifest
        items = self._load_manifest()

        # 更新或追加
        found = False
        for item in items:
            if isinstance(item, dict) and normalize_code(str(item.get("code", ""))) == code:
                item["name"] = name or item.get("name", "")
                item["market"] = market or item.get("market", "")
                found = True
                break
        if not found:
            items.append({"code": code, "name": name, "market": market})

        # 写入
        json_str = json.dumps(items, ensure_ascii=False, indent=2)
        content = f"window.GUZHI_LIST = {json_str};\n"
        atomic_write_text(manifest_path, content)
        logger.info(f"更新 manifest: {manifest_path} ({len(items)} 个标的)")

    def _load_manifest(self) -> list:
        """读取现有 manifest.js"""
        manifest_path = self.data_dir / "manifest.js"
        if not manifest_path.exists():
            return []
        text = manifest_path.read_text(encoding="utf-8")
        match = re.search(r'window\.GUZHI_LIST\s*=\s*(\[[\s\S]*?\])\s*;?', text)
        if not match:
            return []
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            return []

    def generate_scan_index(self):
        """生成 scan-index.js（市场扫描索引）

        扫描 data/ 目录下所有 {6位数字}.js 文件，
        从每个文件的 window.GUZHI[code] 中提取分区与展示字段。
        """
        items = []
        skipped = 0

        for js_file in sorted(self.data_dir.glob("[0-9]" * 6 + ".js")):
            code = js_file.stem
            try:
                text = js_file.read_text(encoding="utf-8")
                # 提取 JSON
                match = re.search(
                    rf'window\.GUZHI\s*\[\s*["\']({re.escape(code)})["\']\s*\]\s*=\s*',
                    text
                )
                if not match:
                    skipped += 1
                    continue

                # 提取 JSON 对象
                start = match.end()
                obj = self._extract_json_from_text(text, start)
                if obj is None:
                    skipped += 1
                    continue

                snap = obj.get("snapshot", {})
                if not snap.get("price") or not obj.get("zones"):
                    skipped += 1
                    continue

                levels = obj.get("levels", {})
                buy_line = obj.get("buyLine", {})
                fair_range = obj.get("fairRange", {})

                items.append({
                    "code": obj.get("code", code),
                    "name": obj.get("name", ""),
                    "market": obj.get("market", market_of(code)),
                    "symbol": obj.get("symbol", f"{market_of(code)}{code}"),
                    "snapPrice": snap.get("price"),
                    "marketCap": snap.get("marketCap"),
                    "pe": snap.get("peTTM"),
                    "pb": snap.get("pb"),
                    "divYield": snap.get("divYield"),
                    "midPoint": obj.get("midPoint"),
                    "buyZone": levels.get("buyZone", buy_line.get("zone")),
                    "watchLine": levels.get("watchLine"),
                    "fairHigh": levels.get("fairHigh", fair_range.get("high")),
                    "fairLow": levels.get("fairLow", fair_range.get("low")),
                    # Case-First 状态：scan 页据此把“仅参考/不参与”的标的从击球区里分开显示
                    "playbook": obj.get("playbook"),
                    "valuationStatus": obj.get("valuationStatus"),
                    "actionableBuy": obj.get("actionableBuy", True),
                    "oddsRatio": (obj.get("oddsProfile") or {}).get("oddsRatio") if isinstance(obj.get("oddsProfile"), dict) else None,
                    "floorPrice": (obj.get("downsideFloor") or {}).get("floorPrice") if isinstance(obj.get("downsideFloor"), dict) else None,
                    "safetyDiscount": (obj.get("levels") or {}).get("safetyDiscount") if isinstance(obj.get("levels"), dict) else None,
                    "redFlagCount": len((obj.get("forensics") or {}).get("redFlags") or []) if isinstance(obj.get("forensics"), dict) else 0,
                    "topology": (obj.get("driverTree") or {}).get("topology") if isinstance(obj.get("driverTree"), dict) else None,
                    "redTeamPass": (obj.get("redTeamReview") or {}).get("pass") if isinstance(obj.get("redTeamReview"), dict) else None,
                    "oppScore": _calc_opp_score_safe(obj),
                    "zones": [
                        {"min": z.get("min"), "max": z.get("max"),
                         "label": z.get("label"), "tone": z.get("tone")}
                        for z in obj.get("zones", [])
                    ],
                    "ts": obj.get("dataTimestamp"),
                })
            except Exception as e:
                logger.debug(f"scan-index 跳过 {code}: {e}")
                skipped += 1

        # 按代码排序
        items.sort(key=lambda x: x["code"])

        # 生成文件
        built_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ts_vals = sorted(str(x.get("ts") or "")[:10] for x in items if str(x.get("ts") or ""))
        data_as_of = ts_vals[-1] if ts_vals else ""
        oldest_ts = ts_vals[0] if ts_vals else ""
        content = (
            f'window.GUZHI_SCAN = window.GUZHI_SCAN || {{}};\n'
            f'window.GUZHI_SCAN.builtAt = "{built_at}";\n'
            f'window.GUZHI_SCAN.dataAsOf = "{data_as_of}";\n'
            f'window.GUZHI_SCAN.oldestDataTimestamp = "{oldest_ts}";\n'
            f'window.GUZHI_SCAN.items = {json.dumps(items, ensure_ascii=False, indent=2)};\n'
        )

        scan_path = self.data_dir / "scan-index.js"
        atomic_write_text(scan_path, content)
        logger.info(f"生成 scan-index.js: {len(items)} 个标的, 跳过 {skipped}")
        try:
            from .cross_ranker import load_or_build_cross_rankings
            load_or_build_cross_rankings(self.data_dir.parent)
        except Exception:
            pass

    def _extract_json_from_text(self, text: str, start: int) -> Optional[dict]:
        """从文本指定位置提取 JSON 对象"""
        if start >= len(text) or text[start] != '{':
            return None
        depth = 0
        in_string = False
        escape = False
        for i in range(start, len(text)):
            ch = text[i]
            if escape:
                escape = False
                continue
            if ch == '\\':
                escape = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:i + 1])
                    except json.JSONDecodeError:
                        return None
        return None

    # ================================================================
    #  Run 文件管理
    # ================================================================

    def create_run(self, target_codes: list[str], label: str = "") -> dict:
        """创建批量运行控制文件"""
        import re as _re
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
        if label:
            safe_label = _re.sub(r"[^A-Za-z0-9_-]+", "-", str(label)).strip("-")[:40]
            if safe_label:
                run_id += f"-{safe_label}"

        run = {
            "runId": run_id,
            "parentRunId": None,
            "targetCodes": [normalize_code(c) for c in target_codes],
            "outputDir": str(self.output_dir).replace("\\", "/"),
            "status": "running",
            "createdAt": now_iso_local(),
            "updatedAt": now_iso_local(),
            "completedCodes": [],
            "failedCodes": [],
            "notes": [],
            "waveAgents": [],
        }

        run_path = self.runs_dir / f"{run_id}.json"
        atomic_write_text(run_path, json.dumps(run, ensure_ascii=False, indent=2))
        logger.info(f"创建 run 文件: {run_path}")
        return run

    def load_run(self, run_id: str) -> Optional[dict]:
        """加载 run 文件"""
        run_path = self.runs_dir / f"{run_id}.json"
        if not run_path.exists():
            # 尝试模糊匹配
            matches = list(self.runs_dir.glob(f"*{run_id}*.json"))
            if matches:
                run_path = matches[0]
            else:
                return None
        return json.loads(run_path.read_text(encoding="utf-8"))

    def save_run(self, run: dict):
        """保存 run 文件"""
        run["updatedAt"] = now_iso_local()
        run_id = run.get("runId", "unknown")
        run_path = self.runs_dir / f"{run_id}.json"
        atomic_write_text(run_path, json.dumps(run, ensure_ascii=False, indent=2))

    def get_missing_codes(self, run: dict) -> list[str]:
        """计算 run 中尚未完成的代码"""
        target = [normalize_code(c) for c in run.get("targetCodes", [])]
        completed = set(normalize_code(c) for c in run.get("completedCodes", []))
        missing = [c for c in target if c not in completed]
        return missing



def _calc_opp_score_safe(obj: dict) -> float:
    try:
        from .cross_ranker import score_candidate_opp
        return score_candidate_opp(obj).get("oppScore")
    except Exception:
        return None
