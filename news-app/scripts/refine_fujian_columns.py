"""为福建源改用真实新闻栏目作为 list_url（2026-11-20）。

问题：验证阶段对不少源用「首页」通过了（首页能解析出条目），但首页并非
合适的列表页——真正的新闻在 /xxgk/xwgg/gzdt/、/cms/html/<abbr>xrmzf/ 等栏目下。
表现为抓取时首页被 WAF 挑战页替代、或首页条目被去重掉，最终入库 0 篇。

策略：对每个源，用真实 Fetcher 在「首页提取的候选栏目」里找一个能解析出
条目最多的 URL 作为 list_url（要求与首页同站），并验证首条详情正文非空。
结果写入 data/fujian_column_refine.json。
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

VAL = json.loads((ROOT / "data" / "fujian_validation.json").read_text())
SEM = asyncio.Semaphore(6)

# 常见政务栏目路径模式（含日期目录或 t20 时间戳）
COL_URL = re.compile(
    r"(xxgk/xwgg|xwzx|xwdt|ywdt|zwdt|gzdt|xzdt|zcwj|xzwj|zwgk|"
    r"/news/|/dt/|newslist|list\.s?html)", re.I)
# 明显不是新闻列表的路径
SKIP = re.compile(r"(login|register|sitemap|feedback|search|"
                   r"member|app/|api/|weixin|wechat|zhuanti|专题)", re.I)


def core_host(url: str) -> str:
    h = urlparse(url).netloc.lower()
    parts = [p for p in h.split(".") if p not in ("www", "")]
    return ".".join(parts[-3:]) if len(parts) >= 3 else h


def candidates_from_home(html: str, base: str) -> list[str]:
    """从首页提取疑似新闻栏目 URL（限本站、按链接文本+路径特征）。"""
    out, seen = [], set()
    core = core_host(base)
    for m in re.finditer(r"<a[^>]+href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", html, re.S):
        href = m.group(1)
        text = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        u = urljoin(base, href)
        if not u.startswith("http") or core not in core_host(u):
            continue
        if SKIP.search(u) or u in seen:
            continue
        # 栏目线索：链接文本像栏目名，或路径像栏目目录
        if not (COL_URL.search(u) or re.search(r"要闻|动态|新闻|政务|通知|公告|资讯|要闻", text)):
            continue
        if len(text) > 20:
            continue
        seen.add(u)
        out.append(u)
    return out[:14]


async def probe_list(url: str, src_template: dict) -> tuple[int, str]:
    s = Source(**{**src_template, "list_url": url})
    f = Fetcher(s)
    try:
        items = await f.fetch_list(max_items=25)
    except Exception:
        return 0, ""
    if not items:
        return 0, ""
    best = ""
    for it in items[:2]:
        u = getattr(it, "url", "") or ""
        if not u:
            continue
        try:
            d = await f.fetch_detail(u)
            t = len(getattr(d, "content_text", "") or "")
            if t > len(best):
                best = "x" * t
        except Exception:
            pass
    return len(items), best


async def refine(r: dict) -> dict:
    out = dict(r)
    out["refined_list_url"] = ""
    out["refined_items"] = 0
    out["refine_note"] = ""
    home = r.get("home_real") or r["home"]
    try:
        html = disco.curl(home)
    except Exception as e:
        out["refine_note"] = f"首页取回失败 {type(e).__name__}"
        return out
    cands = candidates_from_home(html, home)
    tmpl = dict(name=r["name"], region_province=r["province"], region_city=r["city"],
                region_district=r["district"], region_org="", region_area="",
                level=r["level"], base_url=home, fetch_type="html",
                selector_config={}, enabled=1)
    best = (0, "")
    async with SEM:
        for u in cands:
            n, body = await probe_list(u, tmpl)
            if n > best[0]:
                best = (n, u)
                if n >= 15 and body:
                    break
    if best[1]:
        out["refined_list_url"] = best[1]
        out["refined_items"] = best[0]
        out["refine_note"] = f"栏目解析 {best[0]} 条"
    else:
        out["refine_note"] = "首页无可用栏目"
    return out


async def main():
    # 只处理入库 0 篇的源
    first = json.loads((ROOT / "data" / "fujian_first_fetch.json").read_text())
    zero_ids = {x["id"] for x in first if (x.get("inserted") or 0) == 0}
    con = sqlite3.connect(ROOT / "data" / "news.db")
    idmap = {name: sid for sid, name in con.execute(
        "select id,name from sources where region_province='福建省'")}
    con.close()
    targets = [r for r in VAL if r["name"] in idmap and idmap[r["name"]] in zero_ids]
    print(f"待细化栏目 {len(targets)} 个源", flush=True)
    results = []
    for r in targets:
        v = await refine(r)
        results.append(v)
        print(f"  {v['district']:<8} {v['refined_items']:>3}条  {v['refine_note'][:22]:<22} "
              f"{v['refined_list_url'][:70]}", flush=True)
    (ROOT / "data" / "fujian_column_refine.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = sum(1 for r in results if r["refined_items"] >= 5)
    print(f"\n找到可用栏目: {ok}/{len(results)}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
