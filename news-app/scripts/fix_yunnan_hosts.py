"""用实测可达的协议修正云南失败源的域名（2026-11-24）。

部分源在导航表里记的域名已过期或协议不对（如楚雄市实际是 cxs.gov.cn 而非
cxz.gov.cn；玉溪澄江是 yncj.gov.cn 而非 chengjiang.gov.cn）。这里对失败源
逐个尝试 http/https × 带/不带 www，取实测可返回 >3KB 的那个写回导航表。
"""
from __future__ import annotations

import json
import ssl
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "Chrome/124.0 Safari/537.36")
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def variants(u: str) -> list[str]:
    host = urlparse(u).netloc
    bare = host.replace("www.", "")
    out = []
    for h in {host, bare}:
        for scheme in ("https", "http"):
            out.append(f"{scheme}://{h}/")
    return out


def probe(u: str) -> int:
    for _ in range(3):
        try:
            req = urllib.request.Request(u, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15, context=CTX) as r:
                return len(r.read())
        except Exception:
            pass
    return 0


def main():
    nav = json.loads((ROOT / "data" / "yunnan_nav.json").read_text())
    reg = json.loads((ROOT / "app" / "data" / "regions.json").read_text())
    val = json.loads((ROOT / "data" / "yunnan_validation.json").read_text())
    failed = {(r["city"], r["district"]) for r in val if not r.get("detail_ok")}

    targets = []
    for p in reg["provinces"]:
        if p["name"] != "云南省":
            continue
        for c in p.get("cities", []):
            for x in c.get("districts", []):
                if (c["name"], x["name"]) in failed:
                    targets.append((c["name"], x["name"]))

    def work(t):
        city, dist = t
        for u in variants(nav.get(dist, "")):
            if probe(u) > 3000:
                return city, dist, u
        return city, dist, ""

    fixed = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for city, dist, u in pool.map(work, targets):
            if u:
                fixed[dist] = u
                nav[dist] = u
    print(f"修正可达域名 {len(fixed)} 个")
    for k, v in fixed.items():
        print(f"  {k:<14} {v}")
    (ROOT / "data" / "yunnan_nav.json").write_text(
        json.dumps(nav, ensure_ascii=False, indent=1), encoding="utf-8")
    still = [d for _, d in targets if d not in fixed]
    print(f"仍不可达 {len(still)} 个: {still}")


if __name__ == "__main__":
    main()
