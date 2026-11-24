"""并发首抓云南 98 个新源（2026-11-24）。

复用 runner.run_fetch(source_id=...)；并发 4 + 源间隔，避免触发 WAF 频率限制
（福建接入时的经验：并发 6 会有 21 源 timeout）。不跑解读/热备/推送。
结果写入 data/yunnan_first_fetch.json。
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

CONCURRENCY = 4
TIMEOUT = 180


async def fetch_one(sid: int, name: str, semaphore: asyncio.Semaphore, slot: int) -> dict:
    async with semaphore:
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
    print(f"[{slot:>2}] {name[:26]:<26} {str(out.get('status')):<9} "
          f"入库 {out.get('inserted', 0):>3} found={out.get('found', '-')}", flush=True)
    return out


async def main():
    con = sqlite3.connect(ROOT / "data" / "news.db")
    rows = con.execute(
        "select id,name from sources where region_province='云南省' "
        "and level='district' order by id"
    ).fetchall()
    con.close()
    print(f"云南区县源 {len(rows)} 个，并发 {CONCURRENCY}", flush=True)
    sem = asyncio.Semaphore(CONCURRENCY)
    tasks = [fetch_one(sid, name, sem, i) for i, (sid, name) in enumerate(rows, 1)]
    results = list(await asyncio.gather(*tasks))
    results.sort(key=lambda x: x["id"])
    out = ROOT / "data" / "yunnan_first_fetch.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    total = sum(x.get("inserted", 0) or 0 for x in results)
    got = sum(1 for x in results if (x.get("inserted") or 0) > 0)
    print(f"\n完成: {got}/{len(results)} 源有新增，共入库 {total} 篇 -> {out}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
