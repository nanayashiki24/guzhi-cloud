#!/usr/bin/env python3
"""纯 Python 的 Cloudflare Pages 直传（云端版：凭据走环境变量/Secrets）

用法：python scripts/cf_upload.py --project guzhi-cloud [--force] [--branch main]
环境变量：CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID / CF_PAGES_PROJECT
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import mimetypes
import os
import sys
import time
from pathlib import Path

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = Path(os.environ.get("GUZHI_OUTPUT_DIR", "").strip() or PROJECT_ROOT / "output")
STATE_FILE = PROJECT_ROOT / ".cf-pages-deploy-state.json"
API = "https://api.cloudflare.com/client/v4"
UPLOAD_BATCH = 40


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
    for p in sorted(OUTPUT_DIR.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(OUTPUT_DIR)
        if rel.name.startswith("_") and rel.suffix == ".js":
            continue
        if rel.name in {".env", ".cf-pages-deploy-state.json"}:
            continue
        out.append({
            "path": p,
            "rel": rel.as_posix(),
            "hash": md5_of(p),
            "contentType": mimetypes.guess_type(str(p))[0] or "application/octet-stream",
        })
    return out


def api(token: str, method: str, path: str, *, auth: str = "token",
        json_body=None, form=None, timeout=120) -> requests.Response:
    headers = {"Authorization": f"Bearer {token if auth == 'token' else auth}"} if auth != "none" else {}
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    for attempt in range(3):
        try:
            if form is not None:
                return requests.request(method, f"{API}{path}", headers=headers,
                                        files=form, timeout=timeout)
            body = json.dumps(json_body) if json_body is not None else None
            return requests.request(method, f"{API}{path}", headers=headers,
                                    data=body.encode() if body else None, timeout=timeout)
        except requests.RequestException as e:
            if attempt == 2:
                raise
            print(f"  网络重试 {attempt+1}: {type(e).__name__}")
            time.sleep(3)


def unwrap(r: requests.Response) -> dict:
    d = r.json() if r.text else {}
    if r.status_code >= 400 or not d.get("success", True):
        raise RuntimeError(f"HTTP {r.status_code}: {json.dumps(d, ensure_ascii=False)[:300]}")
    return d.get("result") or {}


def deploy(project: str, force: bool, branch: str = "") -> int:
    api_token, account = load_env()
    files = collect()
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
        api(jwt, "POST", "/pages/assets/upload", json_body=payload)
        print(f"  批 {i // UPLOAD_BATCH + 1}: {len(batch)} 个 OK")

    api(jwt, "POST", "/pages/assets/upsert-hashes",
        json_body={"hashes": [f["hash"] for f in files]})

    manifest = {f"/{f['rel']}": f["hash"] for f in files}
    form = [("manifest", (None, json.dumps(manifest), "application/json"))]
    if branch:
        form.append(("branch", (None, branch)))
    result = unwrap(api(api_token, "POST",
                        f"/accounts/{account}/pages/projects/{project}/deployments",
                        form=form, timeout=300))
    url = result.get("url") or f"https://{project}.pages.dev"

    STATE_FILE.write_text(json.dumps({
        "fingerprint": fp, "project_name": project,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
    }, indent=2), encoding="utf-8")
    print(f"[deploy] ✅ 完成 → {url}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", default=os.environ.get("CF_PAGES_PROJECT", "").strip())
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--branch", default="", help="部署分支（空=production）")
    args = parser.parse_args()
    if not args.project:
        raise SystemExit("❌ 缺 --project 或环境变量 CF_PAGES_PROJECT")
    return deploy(project=args.project, force=args.force, branch=args.branch)


if __name__ == "__main__":
    sys.exit(main())
