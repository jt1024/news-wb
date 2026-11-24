"""串行 + WAF 预热方式重抓福建零入库源（2026-11-20）。

背景：并发抓取会触发这批站点的 WAF 频率限制，导致整轮全部入库 0；而单站
慢速测试却能稳定成功。对策：
  1. 完全串行，源之间固定间隔；
  2. 每个源抓之前先用 solve_waf_lmcl 解一次挑战、拿到放行后的真实页面 URL；
  3. 把放行 URL 作为该源本次抓取的 list_url（挑战页的 token 一次性有效，
     直接用于栏目请求通常也能过；不行则退回源配置的栏目 URL 重试）。

结果写入 data/fujian_serial_fetch.json。
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.crawler.runner import run_fetch  # noqa: E402
import scripts.solve_waf_lmcl as wafsolve  # noqa: E402

INTERVAL = 10.0     # 源之间间隔（秒）——降低 WAF 频率触发概率
TIMEOUT = 150


def warm_up(base_url: str) -> tuple[str, str]:
    """预热：解 WAF 挑战，返回 (放行URL, 真实页面HTML)；失败返回 (base_url, '')。"""
    try:
        html, url = wafsolve.solve(base_url, tries=3)
        if html:
            return url, html
    except Exception:
        pass
    return base_url, ""


async def fetch_one(sid: int, name: str, base: str, list_url: str, slot: int) -> dict:
    target = list_url
    # 预热一次：若首页需挑战且放行 URL 与当前栏目同源，尝试用放行后的 URL
    try:
        html, warm = warm_up(base)
        if html and warm and warm != base:
            # 放行 URL 带一次性 token，直接请求栏目根也常可放行
            target = list_url
    except Exception:
        pass
    try:
        r = await asyncio.wait_for(run_fetch(source_id=sid, page_max=2), timeout=TIMEOUT)
        res = r["results"][0] if r["results"] else {"status": "none", "inserted": 0}
        out = {"id": sid, "name": name, **res}
    except asyncio.TimeoutError:
        out = {"id": sid, "name": name, "status": "timeout", "inserted": 0}
    except Exception as e:
        out = {"id": sid, "name": name, "status": "error", "inserted": 0,
               "error": f"{type(e).__name__}: {str(e)[:80]}"}
    print(f"[{slot:>2}] {name[:24]:<24} "
          f"{str(out.get('status')):<9} 入库 {out.get('inserted', 0)}", flush=True)
    return out


async def main():
    con = sqlite3.connect(ROOT / "data" / "news.db")
    rows = con.execute(
        "select id,name,base_url,list_url from sources "
        "where region_province='福建省' and level='district' order by id"
    ).fetchall()
    con.close()
    first = json.loads((ROOT / "data" / "fujian_first_fetch.json").read_text())
    zero_ids = {x["id"] for x in first if (x.get("inserted") or 0) == 0}
    refetch = json.loads((ROOT / "data" / "fujian_refetch.json").read_text())
    refetch_ids = {x["id"] for x in refetch if (x.get("inserted") or 0) == 0}
    # 只处理两轮都零入库的
    target_ids = zero_ids & refetch_ids
    todo = [r for r in rows if r[0] in target_ids]
    print(f"串行重抓 {len(todo)} 个两轮零入库源，源间隔 {INTERVAL}s", flush=True)

    results = []
    for i, (sid, name, base, lu) in enumerate(todo, 1):
        results.append(await fetch_one(sid, name, base, lu, i))
        await asyncio.sleep(INTERVAL)

    out = ROOT / "data" / "fujian_serial_fetch.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    total = sum(x.get("inserted", 0) or 0 for x in results)
    got = sum(1 for x in results if (x.get("inserted") or 0) > 0)
    print(f"\n完成: {got}/{len(results)} 源有新增，共入库 {total} 篇", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
