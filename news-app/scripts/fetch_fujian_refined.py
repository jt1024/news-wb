"""按细化后的真实栏目重抓福建零入库源（2026-11-20）。

背景：首抓时这些源的 list_url 是首页，首页会返回 WAF 挑战页或条目被去重，
导致入库 0 篇。现已通过栏目细化 + WAF 挑战求解，把 list_url 换成真实新闻栏目
（如 /cms/html/<abbr>xrmzf/、/xxgk/、/zwgk/），此处重抓。

低并发 + 源间隔，避免触发 WAF 频率限制。结果写入 data/fujian_refetch.json。
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.crawler.runner import run_fetch  # noqa: E402

CONCURRENCY = 3
TIMEOUT = 180
INTERVAL = 5.0


async def fetch_one(sid: int, name: str, sem: asyncio.Semaphore, slot: int) -> dict:
    async with sem:
        try:
            r = await asyncio.wait_for(
                run_fetch(source_id=sid, page_max=2), timeout=TIMEOUT)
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
    first = json.loads((ROOT / "data" / "fujian_first_fetch.json").read_text())
    zero_ids = {x["id"] for x in first if (x.get("inserted") or 0) == 0}
    con = sqlite3.connect(ROOT / "data" / "news.db")
    rows = con.execute(
        "select id,name from sources where region_province='福建省' and level='district' order by id"
    ).fetchall()
    con.close()
    todo = [(sid, name) for sid, name in rows if sid in zero_ids]
    print(f"按真实栏目重抓 {len(todo)} 个源，并发 {CONCURRENCY}", flush=True)
    sem = asyncio.Semaphore(CONCURRENCY)
    tasks = [fetch_one(sid, name, sem, i) for i, (sid, name) in enumerate(todo, 1)]
    results = list(await asyncio.gather(*tasks))
    results.sort(key=lambda x: x["id"])
    out = ROOT / "data" / "fujian_refetch.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    total = sum(x.get("inserted", 0) or 0 for x in results)
    got = sum(1 for x in results if (x.get("inserted") or 0) > 0)
    print(f"\n完成: {got}/{len(results)} 源有新增，共入库 {total} 篇", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
