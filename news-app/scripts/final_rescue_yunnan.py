"""云南剩余失败源最后一轮抢救（2026-11-24）。

针对两类残余问题：
  A. 「首页取回失败 URLError」——多��并发/瞬时故障导致，改为串行 + 多次重试；
  B. 「首页无栏目页候选」——首页 JS 渲染、静态 HTML 里没有栏目链接。
     这类站与大理同套 CMS（栏目形如 /<前缀>xrmzf/c<栏目id>/pc/list.html），
     用已验证过的栏目 id 组合（c102086/c102087/c102199/c102172 等）构造候选，
     逐个用 Fetcher 实测（条目 >=5 且详情正文 >=100 字）。

结果合并写回 data/yunnan_validation.json。
"""
from __future__ import annotations

import asyncio
import json
import re
import ssl
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.crawler.base import Fetcher  # noqa: E402
from app.models import Source  # noqa: E402

VAL = ROOT / "data" / "yunnan_validation.json"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

# 大理州验证过的栏目 id（同一套 CMS，跨市通用）
COL_IDS = ["c102086", "c102087", "c102199", "c102172", "c100129",
           "c102073", "c102074", "c102075", "c102085", "c102190"]
# 站点前缀候选（由区县拼音缩写推导）
PREFIX_HINT = {
    "楚雄市": "cxzrmzf", "双柏县": "shbxrmzf", "牟定县": "mdxrmzf",
    "南华县": "nhxrmzf", "永仁县": "yrxrmzf", "元谋县": "ymxrmzf",
    "武定县": "wdxrmzf", "禄丰县": "lfxrmzf", "大理市": "dlzrmzf",
    "墨江哈尼族自治县": "mojxrmzf", "澜沧拉祜族自治县": "lcxrmzf",
    "河口瑶族自治县": "hkxrmzf", "华坪县": "hpxrmzf",
}
# 站内前缀兜底：从域名去掉 www./gov.cn 再加 xrmzf
LIST_PAT = re.compile(r"(/[a-z0-9]+xrmzf/[a-z0-9/]*c?\d*/pc/list\.html)", re.I)


def curl(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as resp:
        data = resp.read()
    for enc in ("utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="ignore")


async def fetch_retry(url: str, tries: int = 4) -> tuple[str, str]:
    """多次重试取页面（应对 502/超时等瞬时故障）。"""
    p = urlparse(url)
    alts = [url]
    if p.netloc:
        alts.append(("http://" if p.scheme == "https" else "https://") + p.netloc + (p.path or "/"))
    last = None
    for _ in range(tries):
        for u in alts:
            try:
                return u, curl(u)
            except Exception as e:
                last = e
        await asyncio.sleep(2.0)
    raise last or RuntimeError("unreachable")


async def probe(u: str, tmpl: dict) -> tuple[int, int]:
    s = Source(**{**tmpl, "list_url": u})
    f = Fetcher(s)
    try:
        items = await f.fetch_list(max_items=25)
    except Exception:
        return 0, 0
    if len(items) < 5:
        return 0, 0
    best = 0
    for it in items[:3]:
        u2 = getattr(it, "url", "") or ""
        if not u2:
            continue
        try:
            d = await f.fetch_detail(u2)
            n = len(getattr(d, "content_text", "") or "")
            best = max(best, n)
            if best >= 100:
                break
        except Exception:
            pass
    return len(items), best


async def handle(r: dict) -> dict:
    out = dict(r)
    out["final_list_url"] = ""
    out["items"] = 0
    out["detail_ok"] = False
    out["detail_len"] = 0
    out["reason"] = ""
    home = r.get("home_real") or r["home"]
    try:
        real, html = await fetch_retry(home)
    except Exception as e:
        out["reason"] = f"首页取回失败 {type(e).__name__}"
        return out
    out["home_real"] = real
    host = urlparse(real).netloc
    tmpl = dict(name=r["name"], region_province="云南省", region_city=r["city"],
                region_district=r["district"], region_org="", region_area="",
                level="district", base_url=real, fetch_type="html",
                selector_config={}, enabled=1)

    cands: list[str] = []
    # 1) 首页里的栏目页链接
    for m in LIST_PAT.finditer(html):
        u = urljoin(real, m.group(1))
        if u not in cands:
            cands.append(u)
    # 2) 按 CMS 栏目 id 规律构造
    prefixes = [PREFIX_HINT.get(r["district"], "")]
    bare = host.replace("www.", "").split(".")[0]
    prefixes += [f"{bare}xrmzf", f"{bare}rmzf"]
    for pre in [p for p in prefixes if p]:
        for cid in COL_IDS:
            u = f"{real.split(host)[0]}{host}/{pre}/{cid}/pc/list.html"
            if u not in cands:
                cands.append(u)
    # 3) 首页本身
    order = [real] + cands
    best = (0, 0, "")
    for u in order[:26]:
        n, dl = await probe(u, tmpl)
        if dl >= 100 and n > best[0]:
            best = (n, dl, u)
            if n >= 15 and dl >= 300:
                break
    if best[2]:
        out.update(final_list_url=best[2], items=best[0], detail_ok=True,
                   detail_len=best[1], reason="")
    else:
        out["reason"] = f"候选 {len(order)} 个均无正文"
    return out


async def main():
    data = json.loads(VAL.read_text())
    fails = [r for r in data if not r.get("detail_ok")]
    print(f"最后一轮抢救 {len(fails)} 个源（串行 + 重试 + 栏目规律）", flush=True)
    results = []
    for i, r in enumerate(fails, 1):
        v = await handle(r)
        results.append(v)
        mark = "OK " if v["detail_ok"] else "   "
        print(f"{mark}[{i:>2}] {v['city'][:6]:<7}{v['district'][:12]:<13} {v['items']:>3}条 "
              f"{v['detail_len']:>5}字 {v['final_list_url'][:46]} {v['reason'][:20]}", flush=True)
    by = {(r["city"], r["district"]): r for r in results}
    for r in data:
        if (r["city"], r["district"]) in by:
            r.update(by[(r["city"], r["district"])])
    VAL.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = sum(1 for r in data if r["detail_ok"])
    print(f"\n最终通过: {ok}/{len(data)}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
