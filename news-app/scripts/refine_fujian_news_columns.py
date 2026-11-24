"""为福建源定位「新闻动态」类栏目（而非信息公开/文件目录）（2026-11-20）。

问题：上一轮 refine 选出的栏目多为 /xxgk/、/zwgk/ 等「信息公开」目录，
抓到的是通知公告、区府文件（tzgg/gsgg/qzfwj 等），这类内容库里已存在（省级
源或其它同市源收录过），去重后入库 0 篇。

对策：排除文件/公告类路径（tzgg/gsgg/qzfwj/zwgk/zfxxgkml/document/
notice/xxfb/gsgg 等），优先「工作动态/政务动态/今日XX/新闻动态」类栏目
（gzdt/xwdt/jrdt/jrsm/xwzx/bmdt/ywdt/xzdt），再用 Fetcher 实测条目数与
详情正文。结果写入 data/fujian_news_columns.json。
"""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urljoin, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.crawler.base import Fetcher  # noqa: E402
from app.models import Source  # noqa: E402
import scripts.discover_fujian as disco  # noqa: E402
import scripts.solve_waf_lmcl as wafsolve  # noqa: E402

SEM = asyncio.Semaphore(5)

# 文件/公告类，排除
DOC_PAT = re.compile(
    r"(tzgg|gsgg|qzfwj|zwgk\w*|zfxxgkml|zcfg|xxfb|gggs|notice|document|"
    r"zcwj|zfwj|xxgk$|/xxgk/|bgxz|ghjh|xzcf|jdjh|zdgz)", re.I)
# 新闻动态类，优先
NEWS_PAT = re.compile(
    r"(gzdt|xwdt|jrdt|jrsm|xwzx|bmdt|ywdt|xzdt|bmxw|mzdt|"
    r"zwdt|ywxx|news)", re.I)
TEXT_NEWS = re.compile(r"(工作动态|政务动态|新闻动态|本地新闻|今日|要闻|"
                       r"媒体聚焦|部门动态|时政要闻|工作简报|信息动态)")


def core_host(url: str) -> str:
    h = urlparse(url).netloc.lower()
    parts = [p for p in h.split(".") if p not in ("www", "")]
    return ".".join(parts[-3:]) if len(parts) >= 3 else h


def candidates(html: str, base: str) -> list[tuple[int, str]]:
    """返回 [(优先级, url)]，新闻类优先。"""
    core = core_host(base)
    out: list[tuple[int, str]] = []
    seen = set()
    for m in re.finditer(r"<a[^>]+href=[\"']([^\"'\#]+)[\"'][^>]*>(.*?)</a>", html, re.S):
        href = m.group(1)
        text = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        u = urljoin(base, href)
        if not u.startswith("http") or core not in core_host(u) or u in seen:
            continue
        if len(text) > 18 and not TEXT_NEWS.search(text):
            continue
        if re.search(r"\.(pdf|doc|docx|xls|xlsx|zip)$", u):
            continue
        if DOC_PAT.search(u):
            continue
        prio = 0
        if NEWS_PAT.search(u) or TEXT_NEWS.search(text):
            prio = 1
        if re.search(r"(xwzx|xwdt|gzdt|news)", u, re.I) and "/cms/html/" not in u:
            prio = 0
        seen.add(u)
        out.append((prio, u))
    out.sort(key=lambda x: x[0])
    return out[:16]


async def probe(url: str, tmpl: dict) -> tuple[int, int]:
    s = Source(**{**tmpl, "list_url": url})
    f = Fetcher(s)
    try:
        items = await f.fetch_list(max_items=25)
    except Exception:
        return 0, 0
    if not items:
        return 0, 0
    dlen = 0
    try:
        d = await f.fetch_detail(items[0].url)
        dlen = len(getattr(d, "content_text", "") or "")
    except Exception:
        pass
    return len(items), dlen


async def work(row) -> dict:
    sid, name, base, old_lu = row
    out = {"id": sid, "name": name, "old_list_url": old_lu,
           "new_list_url": "", "items": 0, "detail_len": 0, "note": ""}
    html = ""
    try:
        html, _ = wafsolve.solve(base, tries=2)
    except Exception:
        html = ""
    if not html:
        try:
            html = disco.curl(base)
        except Exception:
            out["note"] = "首页取回失败"
            return out
    tmpl = dict(name=name, region_province="福建省", region_city="",
                region_district=name, region_org="", region_area="",
                level="district", base_url=base, fetch_type="html",
                selector_config={}, enabled=1)
    best = (0, 0, "")
    async with SEM:
        for prio, u in candidates(html, base):
            n, dl = await probe(u, tmpl)
            if n > best[0] or (n == best[0] and dl > best[1]):
                best = (n, dl, u)
            if n >= 15 and dl >= 200:
                break
    out.update(new_list_url=best[2], items=best[0], detail_len=best[1],
               note=f"解析 {best[0]} 条" if best[2] else "无可用新闻栏目")
    return out


async def main():
    con = sqlite3.connect(ROOT / "data" / "news.db")
    rows = con.execute(
        "select id,name,base_url,list_url from sources "
        "where region_province='福建省' and level='district' order by id"
    ).fetchall()
    con.close()
    first = json.loads((ROOT / "data" / "fujian_first_fetch.json").read_text())
    zero = {x["id"] for x in first if (x.get("inserted") or 0) == 0}
    todo = [r for r in rows if r[0] in zero]
    print(f"为 {len(todo)} 个零入库源定位新闻栏目", flush=True)
    results = []
    for i, r in enumerate(todo, 1):
        v = await work(r)
        results.append(v)
        print(f"[{i:>2}] {v['name'].replace('福建省','').replace('人民政府',''):<8} "
              f"{v['items']:>3}条 正文{v['detail_len']:>5}字  {v['new_list_url'][:62]}", flush=True)
    (ROOT / "data" / "fujian_news_columns.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = sum(1 for r in results if r["items"] >= 5)
    print(f"\n找到新闻栏目: {ok}/{len(results)}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
