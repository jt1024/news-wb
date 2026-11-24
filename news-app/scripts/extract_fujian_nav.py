"""从福建省政府门户与各设区市门户提取 85 个区县官网域名（2026-11-20）。

来源：
  * 福建省人民政府门户 www.fj.gov.cn 首页的「市、县(区)」链接列表（权威全集）；
  * 各设区市门户首页的「县市区网站」导航（补全平潭等省直管单位）。

用 app/data/regions.json 的福建区县名单匹配链接文字，输出 区县 -> 域名。
结果写入 data/fujian_nav.json，供 discover_fujian.py 使用。
"""
from __future__ import annotations

import json
import re
import ssl
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

# 省级权威源 + 各设区市门户
PAGES = [
    "https://www.fj.gov.cn/",
    "https://www.fujian.gov.cn/",
    "https://www.fuzhou.gov.cn/",
    "https://www.xm.gov.cn/",
    "https://www.zhangzhou.gov.cn/",
    "https://www.quanzhou.gov.cn/",
    "https://www.sm.gov.cn/",
    "https://www.putian.gov.cn/",
    "https://www.np.gov.cn/",
    "https://www.longyan.gov.cn/",
    "https://www.ningde.gov.cn/",
]


def curl(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as resp:
        data = resp.read()
    for enc in ("utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="ignore")


def load_names() -> list[str]:
    d = json.loads((ROOT / "app" / "data" / "regions.json").read_text())
    names = []
    for p in d["provinces"]:
        if p["name"] != "福建省":
            continue
        for c in p.get("cities", []):
            for x in c.get("districts", []):
                n = x["name"]
                names.append(n)
                short = re.sub(r"(土家族|苗族|畲族|回族|自治县|县$|市$|区$)", "", n)
                if short and short != n:
                    names.append(short)
    return sorted(set(names), key=len, reverse=True)


def extract(html: str, base: str, names: list[str]) -> dict[str, str]:
    found = {}
    for m in re.finditer(r"<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", html, re.S):
        href, text = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if not href or href.startswith(("#", "javascript", "mailto")):
            continue
        for n in names:
            if n and n in text and len(text) <= len(n) + 10:
                u = urljoin(base, href)
                host = urlparse(u).netloc
                if host and ("gov.cn" in host or ".gov." in host):
                    found.setdefault(n, f"{urlparse(u).scheme}://{host}/")
                break
    return found


def scan(page: str, names: list[str]) -> tuple[str, dict[str, str]]:
    try:
        html = curl(page)
    except Exception as e:
        return page, {}
    return page, extract(html, page, names)


def main():
    names = load_names()
    print(f"福建区县候选名 {len(names)} 个", flush=True)
    merged: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for page, got in pool.map(lambda p: scan(p, names), PAGES):
            print(f"[{page}] -> {len(got)} 个匹配", flush=True)
            for n, u in got.items():
                merged.setdefault(n, u)
    print(f"\n=== 汇总 {len(merged)} 个 ===", flush=True)
    for n, u in sorted(merged.items()):
        print(f"  {n:<12} {u}", flush=True)
    out = ROOT / "data" / "fujian_nav.json"
    out.write_text(json.dumps(merged, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n结果 -> {out}", flush=True)


if __name__ == "__main__":
    main()
