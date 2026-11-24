"""补抓云南：新增的 21 个源 + 首抓零入库的区县（2026-11-24）。

首抓时楚雄系 8 源因正文提取 bug（正文在 form 容器内被 decompose 掉）未入库，
文山/临沧等部分源当时域名或协议不对；现均已修正，重新抓取。
串行 + 源间隔，避免 WAF 频率限制。结果写入 data/yunnan_supplement.json。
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

TIMEOUT = 180
INTERVAL = 6.0


async def fetch_one(sid: int, name: str, slot: int, sem) -> dict:
    async with sem:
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
    # 首抓已入库的源不用再抓
    first = json.loads((ROOT / "data" / "yunnan_first_fetch.json").read_text())
    done = {x["id"] for x in first if (x.get("inserted") or 0) > 0}
    # 库中已有该区县文章的也不必再抓
    have = {r[0] for r in con.execute(
        "select distinct region_district from news where region_province='云南省' "
        "and region_district!=''")}
    con.close()
    todo = []
    for sid, name in rows:
        dist = name.replace("云南省", "").replace("人民政府", "")
        if sid in done or dist in have:
            continue
        todo.append((sid, name))
    print(f"补抓 {len(todo)} 个源（新增源 + 零入库区县），并发 3", flush=True)
    sem = asyncio.Semaphore(3)
    results = list(await asyncio.gather(
        *[fetch_one(sid, name, i, sem) for i, (sid, name) in enumerate(todo, 1)]))
    out = ROOT / "data" / "yunnan_supplement.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    total = sum(x.get("inserted", 0) or 0 for x in results)
    got = sum(1 for x in results if (x.get("inserted") or 0) > 0)
    print(f"\n补抓完成: {got}/{len(results)} 源有新增，共入库 {total} 篇", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
