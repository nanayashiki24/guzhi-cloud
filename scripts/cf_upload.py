#!/usr/bin/env python3
"""纯 Python 的 Cloudflare Pages 直传（云端版：凭据走环境变量/Secrets）

用法：python scripts/cf_upload.py --project guzhi-cloud [--force] [--branch main] [--allow-empty]
环境变量：CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID / CF_PAGES_PROJECT

安全：collect() 使用发布白名单，只上传站点页面、data 文件与配置的 JSON API；
JSON API 通过 GUZHI_API_PREFIX（GitHub Secret / 本地 env）映射到不公开的路径前缀，
仓库不保存实际前缀；runs/、audit_report.json、retry_codes.txt、日志等永不发布。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import mimetypes
import os
import random
import re
import sys
import time
from pathlib import Path

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = Path(os.environ.get("GUZHI_OUTPUT_DIR", "").strip() or PROJECT_ROOT / "output")
STATE_FILE = PROJECT_ROOT / ".cf-pages-deploy-state.json"
API = "https://api.cloudflare.com/client/v4"
UPLOAD_BATCH = 40

_ROOT_ALLOWED = {"index.html", "guzhi.html", "scan.html", "_headers", "favicon.ico"}
_CODED_JS_RE = re.compile(r"^data/\d{6}\.js$")
_LOCAL_API_RE = re.compile(
    r"^api/(?:guzhi\.json|v1/(?:guzhi\.json|schema\.json|stocks/\d{6}\.json))$")


def _api_prefix() -> str:
    """JSON API 的公开路径前缀（来自 Secret/env，不在仓库保存实际值）。"""
    p = os.environ.get("GUZHI_API_PREFIX", "").strip().strip("/")
    if not p:
        envf = PROJECT_ROOT / ".env"
        if envf.exists():
            for line in envf.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("GUZHI_API_PREFIX="):
                    p = line.split("=", 1)[1].strip().strip("/")
                    break
    return p


def _allowed_rel(rel: str) -> bool:
    """非 API 文件的发布白名单：只允许站点页面与 data 文件进入 Cloudflare Pages。"""
    if rel in _ROOT_ALLOWED:
        return True
    if rel in {"data/manifest.js", "data/scan-index.js"}:
        return True
    return bool(_CODED_JS_RE.match(rel))


def load_env() -> tuple[str, str]:
    envf = PROJECT_ROOT / ".env"
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    if envf.exists():
        for line in envf.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("CLOUDFLARE_API_TOKEN=") and not token:
                token = line.split("=", 1)[1].strip()
            if line.startswith("CLOUDFLARE_ACCOUNT_ID=") and not account:
                account = line.split("=", 1)[1].strip()
    if not token:
        raise SystemExit("❌ 缺 CLOUDFLARE_API_TOKEN")
    if not account:
        raise SystemExit("❌ 缺 CLOUDFLARE_ACCOUNT_ID")
    return token, account


def md5_of(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def collect() -> list[dict]:
    out = []
    skipped = 0
    for p in sorted(OUTPUT_DIR.rglob("*")):
        if not p.is_file():
            continue
        raw_rel = p.relative_to(OUTPUT_DIR).as_posix()
        if raw_rel.startswith("api/"):
            prefix = _api_prefix()
            if not prefix or not _LOCAL_API_RE.match(raw_rel):
                skipped += 1
                continue
            rel = prefix + "/" + raw_rel[4:]
        else:
            if not _allowed_rel(raw_rel):
                skipped += 1
                continue
            rel = raw_rel
        out.append({
            "path": p,
            "rel": rel,
            "hash": md5_of(p),
            "contentType": mimetypes.guess_type(str(p))[0] or "application/octet-stream",
        })
    if skipped:
        print(f"[deploy] 白名单跳过 {skipped} 个非发布文件（runs/audit/retry 等不会上传）")
    return out


def _atomic_write_state(data: dict) -> None:
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix=".cf-state.", suffix=".tmp", dir=str(PROJECT_ROOT))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def api(token: str, method: str, path: str, *, auth: str = "token",
        json_body=None, form=None, timeout=120) -> requests.Response:
    headers = {"Authorization": f"Bearer {token if auth == 'token' else auth}"} if auth != "none" else {}
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    last = None
    for attempt in range(1, 6):
        try:
            if form is not None:
                r = requests.request(method, f"{API}{path}", headers=headers,
                                     files=form, timeout=timeout)
            else:
                body = json.dumps(json_body) if json_body is not None else None
                r = requests.request(method, f"{API}{path}", headers=headers,
                                     data=body.encode() if body else None, timeout=timeout)
            last = r
            if r.status_code not in (408, 429) and r.status_code < 500:
                return r
            retry_after = r.headers.get("Retry-After")
            wait = min(float(retry_after), 30.0) if retry_after and retry_after.replace(".", "", 1).isdigit() else min(2 ** attempt, 30)
        except requests.RequestException as e:
            last = e
            wait = min(2 ** attempt, 30)
            print(f"  网络重试 {attempt}: {type(e).__name__}")
        if attempt < 5:
            time.sleep(wait + random.uniform(0, 1.0))
    if isinstance(last, requests.Response):
        return last
    raise last


def unwrap(r: requests.Response) -> dict:
    try:
        d = r.json() if r.text else {}
    except Exception:  # noqa: BLE001
        d = {}
    if r.status_code >= 400 or not d.get("success", True):
        detail = str(d)[:200] if d else r.text[:200]
        raise RuntimeError(f"HTTP {r.status_code}: {detail}")
    return d.get("result") or {}


def deploy(project: str, force: bool, branch: str = "", allow_empty: bool = False) -> int:
    files = collect()
    stock_files = [f for f in files if _CODED_JS_RE.match(f["rel"])]
    if not stock_files and not allow_empty:
        print("拒绝部署：没有可发布的 data/*.js 估值文件；如确需空站点初始化请显式加 --allow-empty")
        return 1
    api_token, account = load_env()
    if not files:
        print("没有可发布文件")
        return 1

    fp = hashlib.sha256("|".join(f"{f['rel']}:{f['hash']}" for f in files).encode()).hexdigest()
    if not force and STATE_FILE.exists():
        try:
            st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if st.get("fingerprint") == fp and st.get("project_name") == project:
                print("[deploy] 内容无变化，跳过（--force 强制）")
                return 0
        except Exception:
            pass
    print(f"[deploy] project={project} {len(files)} 个文件，指纹 {fp[:12]}")

    jwt = unwrap(api(api_token, "GET",
                     f"/accounts/{account}/pages/projects/{project}/upload-token"))["jwt"]

    r = api(jwt, "POST", "/pages/assets/check-missing",
            json_body={"hashes": [f["hash"] for f in files]})
    result = unwrap(r)
    if isinstance(result, list):
        missing = set(result)
    else:
        missing = set(result.get("missing_hashes", []))

    todo = [f for f in files if f["hash"] in missing]
    print(f"[deploy] 上传 {len(todo)}/{len(files)} 个文件（其余已在 CF 缓存）")
    for i in range(0, len(todo), UPLOAD_BATCH):
        batch = todo[i:i + UPLOAD_BATCH]
        payload = [{
            "key": f["hash"],
            "value": base64.b64encode(f["path"].read_bytes()).decode(),
            "metadata": {"contentType": f["contentType"]},
            "base64": True,
        } for f in batch]
        unwrap(api(jwt, "POST", "/pages/assets/upload", json_body=payload))
        print(f"  批 {i // UPLOAD_BATCH + 1}: {len(batch)} 个 OK")

    unwrap(api(jwt, "POST", "/pages/assets/upsert-hashes",
               json_body={"hashes": [f["hash"] for f in files]}))

    manifest = {f"/{f['rel']}": f["hash"] for f in files}
    form = [("manifest", (None, json.dumps(manifest), "application/json"))]
    if branch:
        form.append(("branch", (None, branch)))
    result = unwrap(api(api_token, "POST",
                        f"/accounts/{account}/pages/projects/{project}/deployments",
                        form=form, timeout=300))
    url = result.get("url") or f"https://{project}.pages.dev"

    _atomic_write_state({
        "fingerprint": fp, "project_name": project,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
    })
    print(f"[deploy] ✅ 完成 → {url}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", default=os.environ.get("CF_PAGES_PROJECT", "").strip())
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--branch", default="", help="部署分支（空=production）")
    parser.add_argument("--allow-empty", action="store_true", help="允许没有 data/*.js 时部署（仅用于首次空项目初始化）")
    parser.add_argument("--list", action="store_true", help="只打印将发布的文件清单（不上传）")
    args = parser.parse_args()
    if args.list:
        files = collect()
        for f in files:
            print(f["rel"])
        return 0
    if not args.project:
        raise SystemExit("❌ 缺 --project 或环境变量 CF_PAGES_PROJECT")
    return deploy(project=args.project, force=args.force, branch=args.branch,
                  allow_empty=args.allow_empty)


if __name__ == "__main__":
    sys.exit(main())
