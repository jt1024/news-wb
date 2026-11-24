"""云南剩余源轻量收尾（2026-11-24）：只测首页 + 少量文字匹配栏目。

前面几版收尾脚本每源要试 10~30 个候选，遇到不可达站点就长时间超时，效率太低。
本版策略：
  1. 首页直接作为候选（楚雄系首页即可解析出本地新闻 /info/<栏目id>/<id>.htm）；
  2. 首页里按链接文字挑「要闻/动态/新闻」类栏目，最多 3 个；
  3. 每个候选只取首条详情验正文，不通就放弃该候选。
串行执行，单源最多 4 次网络往返。结果写回 data/yunnan_validation.json。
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

TEXT_NEWS = re.compile(
    r"(要闻动态|政务动态|新闻动态|本地新闻|时政要闻|工作动态|部门动态|"
    r"乡镇动态|县区要闻|要闻|动态|新闻|资讯|速递)")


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
    it = items[0]
    u2 = getattr(it, "url", "") or ""
    if not u2:
        return len(items), 0
    try:
        d = await f.fetch_detail(u2)
        return len(items), len(getattr(d, "content_text", "") or "")
    except Exception:
        return len(items), 0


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
    cands = [home]
    # 首页文字匹配的栏目（最多 3 个）
    f0 = Fetcher(Source(**{**tmpl, "list_url": home}))
    try:
        async with f0._client() as client:
            html = await f0.get(client, home)
        seen = set()
        for m in re.finditer(r"<a[^>]+href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", html, re.S):
            href = m.group(1)
            text = re.sub(r"<[^>]+>", "", m.group(2)).strip()
            if not text or len(text) > 16 or not TEXT_NEWS.search(text):
                continue
            u = urljoin(home, href)
            if u in seen or core_host(u) != core_host(home):
                continue
            if re.search(r"\.(pdf|doc|docx|xls|xlsx|zip)$", u):
                continue
            seen.add(u)
            cands.append(u)
            if len(cands) >= 4:
                break
    except Exception:
        pass
    best = (0, 0, "")
    for u in cands:
        n, dl = await probe(u, tmpl)
        if dl >= 100 and n > best[0]:
            best = (n, dl, u)
            if n >= 15 and dl >= 300:
                break
    if best[2]:
        out.update(final_list_url=best[2], items=best[0], detail_ok=True,
                   detail_len=best[1], reason="")
    else:
        out["reason"] = f"{len(cands)} 个候选均无正文"
    return out


async def main():
    data = json.loads(VAL.read_text())
    fails = [r for r in data if not r.get("detail_ok")]
    print(f"轻量收尾 {len(fails)} 个源", flush=True)
    results = []
    for i, r in enumerate(fails, 1):
        v = await handle(r)
        results.append(v)
        mark = "OK " if v["detail_ok"] else "   "
        print(f"{mark}[{i:>2}] {v['city'][:6]:<7}{v['district'][:12]:<13} {v['items']:>3}条 "
              f"{v['detail_len']:>5}字 {v['final_list_url'][:40]} {v['reason'][:18]}", flush=True)
    by = {(r["city"], r["district"]): r for r in results}
    for r in data:
        if (r["city"], r["district"]) in by:
            r.update(by[(r["city"], r["district"])])
    VAL.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = sum(1 for r in data if r["detail_ok"])
    print(f"\n最终通过: {ok}/{len(data)}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
