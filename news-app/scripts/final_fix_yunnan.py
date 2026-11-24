"""云南失败源最终收尾（2026-11-24）。

与前几轮的关键差别：
  * 首页不再用 urllib 直连，改为走 Fetcher.get()——自动获得 curl 子进程兜底
    与 -k 跳过证书校验（文山州 8 站是 sansec WAF，Python OpenSSL 握手必失败，
    系统 curl 加 -k 才能通）；
  * 候选栏目除首页提取的 pc/list.html 外，再按同套 CMS 的栏目 id 规律构造
    （大理/楚雄/文山都是 /<前缀>xrmzf/c<栏目id>/pc/list.html 结构）。

结果合并写回 data/yunnan_validation.json。
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from urllib.parse import urljoin, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.crawler.base import Fetcher  # noqa: E402
from app.models import Source  # noqa: E402

VAL = ROOT / "data" / "yunnan_validation.json"
NAV = json.loads((ROOT / "data" / "yunnan_nav.json").read_text())

# 大理州验证过的栏目 id（同一套 CMS，跨市通用）
COL_IDS = ["c102086", "c102087", "c102199", "c102172", "c100129",
           "c102073", "c102074", "c102075", "c102085", "c102190",
           "c102163", "c102117", "c102125", "c102139", "c102196",
           "c102197", "c102204"]
LIST_PAT = re.compile(r"(/[a-z0-9]+xrmzf/[a-z0-9/]*c?\d*/pc/list(?:\.html)?)", re.I)
SEM = asyncio.Semaphore(5)


def core_host(url: str) -> str:
    h = urlparse(url).netloc.lower()
    parts = [p for p in h.split(".") if p not in ("www", "")]
    return ".".join(parts[-3:]) if len(parts) >= 3 else h


async def fetch_html(f: Fetcher, url: str) -> str:
    """走 Fetcher.get：含 curl 子进程兜底与 -k。"""
    async with f._client() as client:
        return await f.get(client, url)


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
    home = NAV.get(r["district"]) or r.get("home_real") or r["home"]
    tmpl = dict(name=r["name"], region_province="云南省", region_city=r["city"],
                region_district=r["district"], region_org="", region_area="",
                level="district", base_url=home, fetch_type="html",
                selector_config={}, enabled=1)
    f0 = Fetcher(Source(**{**tmpl, "list_url": home}))
    try:
        html = await fetch_html(f0, home)
    except Exception as e:
        out["reason"] = f"首页取回失败 {type(e).__name__}"
        return out
    out["home_real"] = home
    host = urlparse(home).netloc
    scheme = urlparse(home).scheme

    cands: list[str] = []
    for m in LIST_PAT.finditer(html):
        u = urljoin(home, m.group(1))
        if u not in cands:
            cands.append(u)
    # 按 CMS 栏目 id 规律构造
    bare = host.replace("www.", "").split(".")[0]
    for pre in {f"{bare}xrmzf", f"{bare}rmzf", f"{r['district'][:2]}xrmzf"}:
        for cid in COL_IDS:
            u = f"{scheme}://{host}/{pre}/{cid}/pc/list.html"
            if u not in cands:
                cands.append(u)
    order = [home] + cands
    best = (0, 0, "")
    for u in order[:30]:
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
    print(f"最终收尾 {len(fails)} 个源", flush=True)
    results = []
    for i, r in enumerate(fails, 1):
        v = await handle(r)
        results.append(v)
        mark = "OK " if v["detail_ok"] else "   "
        print(f"{mark}[{i:>2}] {v['city'][:6]:<7}{v['district'][:12]:<13} {v['items']:>3}条 "
              f"{v['detail_len']:>5}字 {v['final_list_url'][:44]} {v['reason'][:18]}", flush=True)
    by = {(r["city"], r["district"]): r for r in results}
    for r in data:
        if (r["city"], r["district"]) in by:
            r.update(by[(r["city"], r["district"])])
    VAL.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = sum(1 for r in data if r["detail_ok"])
    print(f"\n最终通过: {ok}/{len(data)}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
