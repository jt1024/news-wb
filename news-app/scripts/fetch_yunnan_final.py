"""云南最后一轮串行补抓（2026-11-24）。

文山州站点用 sansec WAF，并发请求会触发限流（首抓并发 4 时 4 个源全部
timeout），这里完全串行、源间隔 12 秒，专抓未入库的源。
结果写入 data/yunnan_final_fetch.json。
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

TIMEOUT = 200
INTERVAL = 12.0


async def fetch_one(sid: int, name: str, slot: int) -> dict:
    try:
        r = await asyncio.wait_for(run_fetch(source_id=sid, page_max=2), timeout=TIMEOUT)
        res = r["results"][0] if r["results"] else {"status": "none", "inserted": 0}
        out = {"id": sid, "name": name, **res}
    except asyncio.TimeoutError:
        out = {"id": sid, "name": name, "status": "timeout", "inserted": 0}
    except Exception as e:
        out = {"id": sid, "name": name, "status": "error", "inserted": 0,
               "error": f"{type(e).__name__}: {str(e)[:80]}"}
    print(f"[{slot:>2}] {name[:26]:<26} {str(out.get('status')):<9} "
          f"入库 {out.get('inserted', 0):>3} found={out.get('found', '-')}", flush=True)
    return out


async def main():
    con = sqlite3.connect(ROOT / "data" / "news.db")
    rows = con.execute(
        "select id,name from sources where region_province='云南省' and level='district' order by id"
    ).fetchall()
    have = {r[0] for r in con.execute(
        "select distinct region_district from news where region_province='云南省' "
        "and region_district!=''")}
    con.close()
    todo = [(sid, name) for sid, name in rows
            if name.replace("云南省", "").replace("人民政府", "") not in have]
    print(f"串行补抓 {len(todo)} 个零入库源，源间隔 {INTERVAL}s", flush=True)
    results = []
    for i, (sid, name) in enumerate(todo, 1):
        results.append(await fetch_one(sid, name, i))
        await asyncio.sleep(INTERVAL)
    out = ROOT / "data" / "yunnan_final_fetch.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    total = sum(x.get("inserted", 0) or 0 for x in results)
    got = sum(1 for x in results if (x.get("inserted") or 0) > 0)
    print(f"\n补抓完成: {got}/{len(results)} 源有新增，共入库 {total} 篇", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
