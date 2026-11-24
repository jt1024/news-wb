"""云南剩余源快速收尾（2026-11-24）：先测首页，再按需试栏目。

实测发现：楚雄系（楚雄市/双柏/牟定/南华/永仁/元谋/武定/禄丰）首页即可解析出
本地新闻（URL 形如 /info/<栏目id>/<id>.htm），不必绕栏目；大理市用 dlsrmzf 前缀。
所以这里先试首页（快），失败再按 CMS 栏目 id 规律构造少量候选。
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

COL_IDS = ["c102086", "c102087", "c102199", "c102172", "c101530",
           "c106675", "c106676", "c102163", "c102085"]
# 栏目页形态：多种 CMS 变体
LIST_PAT = re.compile(
    r"(/[a-z0-9]+[a-z]{1,3}xrmzf/[a-z0-9/]*c?\d*/(?:pc/list(?:\.html)?"
    r"|common_list\.s?html|dtyw\.s?html|xwzx\.s?html|yw\.s?html|index\.s?html))", re.I)
# 用链接文字判断是否为新闻类栏目（更通用，适配各站自定义路径）
TEXT_NEWS = re.compile(
    r"(要闻动态|政务动态|新闻动态|本地新闻|时政要闻|工作动态|部门动态|"
    r"乡镇动态|县区要闻|动态|要闻|新闻|资讯|速递)")
SEM = asyncio.Semaphore(4)


def core_host(url: str) -> str:
    h = urlparse(url).netloc.lower()
    parts = [p for p in h.split(".") if p not in ("www", "")]
    return ".".join(parts[-3:]) if len(parts) >= 3 else h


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
    for it in items[:2]:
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
    # 1) 先试首页（楚雄系等直接可用）
    n, dl = await probe(home, tmpl)
    if dl >= 100 and n >= 5:
        out.update(final_list_url=home, items=n, detail_ok=True,
                   detail_len=dl, reason="")
        return out
    # 2) 首页 + 栏目候选
    f0 = Fetcher(Source(**{**tmpl, "list_url": home}))
    try:
        async with f0._client() as client:
            html = await f0.get(client, home)
    except Exception:
        out["reason"] = "首页取回失败"
        return out
    host = urlparse(home).netloc
    scheme = urlparse(home).scheme
    cands: list[str] = []
    for m in LIST_PAT.finditer(html):
        u = urljoin(home, m.group(1))
        if u not in cands:
            cands.append(u)
    # 按链接文字找新闻类栏目（适配各站自定义路径，如 /xljhpx/c101683/dtyw.shtml）
    for m in re.finditer(r"<a[^>]+href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", html, re.S):
        href = m.group(1)
        text = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if not text or len(text) > 16 or not TEXT_NEWS.search(text):
            continue
        u = urljoin(home, href)
        if core_host(u) != core_host(home) or u in cands:
            continue
        if re.search(r"\.(pdf|doc|docx|xls|xlsx|zip)$", u):
            continue
        cands.append(u)
    bare = host.replace("www.", "").split(".")[0]
    for pre in {f"{bare}xrmzf", f"{bare}srmzf", f"{bare}rmzf"}:
        for cid in COL_IDS[:5]:
            u = f"{scheme}://{host}/{pre}/{cid}/pc/list.html"
            if u not in cands:
                cands.append(u)
    best = (0, 0, "")
    for u in cands[:10]:
        cn, cdl = await probe(u, tmpl)
        if cdl >= 100 and cn > best[0]:
            best = (cn, cdl, u)
            if cn >= 15 and cdl >= 300:
                break
    if best[2]:
        out.update(final_list_url=best[2], items=best[0], detail_ok=True,
                   detail_len=best[1], reason="")
    else:
        out["reason"] = f"首页与 {len(cands[:12])} 个栏目候选均无正文"
    return out


async def main():
    data = json.loads(VAL.read_text())
    fails = [r for r in data if not r.get("detail_ok")]
    print(f"快速收尾 {len(fails)} 个源", flush=True)
    results = []
    for i, r in enumerate(fails, 1):
        v = await handle(r)
        results.append(v)
        mark = "OK " if v["detail_ok"] else "   "
        print(f"{mark}[{i:>2}] {v['city'][:6]:<7}{v['district'][:12]:<13} {v['items']:>3}条 "
              f"{v['detail_len']:>5}字 {v['final_list_url'][:42]} {v['reason'][:20]}", flush=True)
    by = {(r["city"], r["district"]): r for r in results}
    for r in data:
        if (r["city"], r["district"]) in by:
            r.update(by[(r["city"], r["district"])])
    VAL.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = sum(1 for r in data if r["detail_ok"])
    print(f"\n最终通过: {ok}/{len(data)}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
