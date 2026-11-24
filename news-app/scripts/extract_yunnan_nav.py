"""从云南省政府门户与各州市门户提取 129 个区县官网域名（2026-11-23）。

来源：
  * 云南省人民政府门户 www.yn.gov.cn（首页含「州市、区县网站」导航）；
  * 各州市自治州门户首页的「县区网站」导航（补全省门户未列的）。

用 app/data/regions.json 的云南区县名单（含民族自治州/县简称变体）匹配链接文字。
结果写入 data/yunnan_nav.json。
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

PAGES = [
    "https://www.yn.gov.cn/",
    "http://www.yn.gov.cn/",
    "https://www.yn.gov.cn/wzdh/",
    "https://www.km.gov.cn/",       # 昆明
    "https://www.qj.gov.cn/",       # 曲靖
    "https://www.yuxi.gov.cn/",     # 玉溪
    "https://www.baoshan.gov.cn/",  # 保山
    "https://www.zt.gov.cn/",      # 昭通
    "https://www.lijiang.gov.cn/",  # 丽江
    "https://www.puershi.gov.cn/",  # 普洱
    "https://www.lincang.gov.cn/", # 临沧
    "http://www.cxz.gov.cn/",      # 楚雄
    "https://www.hh.gov.cn/",       # 红河
    "http://www.ynws.gov.cn/",     # 文山
    "http://www.xsbn.gov.cn/",   # 西双版纳
    "https://www.dali.gov.cn/",     # 大理
    "http://www.dh.gov.cn/",       # 德宏
    "https://www.nujiang.gov.cn/",  # 怒江
    "https://www.diqing.gov.cn/",   # 迪庆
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
    names: list[str] = []
    for p in d["provinces"]:
        if p["name"] != "云南省":
            continue
        for c in p.get("cities", []):
            for x in c.get("districts", []):
                n = x["name"]
                names.append(n)
                # 民族自治州/县简称变体：去民族后缀、去「县/市/区」
                for suf in ("彝族", "苗族", "白族", "哈尼族", "傣族", "壮族", "回族",
                            "傈僳族", "拉祜族", "佤族", "布朗族", "景颇族", "纳西族",
                            "独龙族", "德昂族", "阿昌族", "普米族", "怒族", "傈僳",
                            "自治州", "自治县", "县", "市", "区"):
                    if n.endswith(suf):
                        base = n[: -len(suf)]
                        if len(base) >= 2:
                            names.append(base)
    # 去掉过短的噪声
    return sorted({n for n in names if len(n) >= 2}, key=len, reverse=True)


def extract(html: str, base: str, names: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for m in re.finditer(r"<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", html, re.S):
        href, text = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if not href or href.startswith(("#", "javascript", "mailto")):
            continue
        if len(text) > 20 or not text:
            continue
        for n in names:
            if n in text and len(text) <= len(n) + 10:
                u = urljoin(base, href)
                host = urlparse(u).netloc
                if host and ("gov.cn" in host or ".gov." in host):
                    found.setdefault(n, f"{urlparse(u).scheme}://{host}/")
                break
    return found


def scan(page: str, names: list[str]):
    try:
        html = curl(page)
    except Exception as e:
        return page, {}, f"{type(e).__name__}"
    return page, extract(html, page, names), ""


def main():
    names = load_names()
    print(f"云南区县候选名 {len(names)} 个", flush=True)
    merged: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for page, got, err in pool.map(lambda p: scan(p, names), PAGES):
            print(f"[{page}] -> {len(got)} 个匹配 {err}", flush=True)
            for n, u in got.items():
                merged.setdefault(n, u)
    print(f"\n=== 汇总 {len(merged)} 个 ===", flush=True)
    for n, u in sorted(merged.items()):
        print(f"  {n:<16} {u}", flush=True)
    out = ROOT / "data" / "yunnan_nav.json"
    out.write_text(json.dumps(merged, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n结果 -> {out}", flush=True)


if __name__ == "__main__":
    main()
