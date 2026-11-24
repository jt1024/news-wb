"""慢速重试抓取福建零入库源（2026-11-20）。

背景：这批南平/龙岩区县站点在短时间高频请求时会返回 JS 混淆的 WAF 挑战页
（974 字节壳页，内含 xFC() 混淆脚本），Fetcher 解析不到条目，于是"抓取成功
但入库 0 篇"。实测：请求间隔拉开后同一 URL 可稳定拿到 10 万字节以上的真实
页面与 70+ 条新闻链接，挑战页不再出现。

策略：完全串行 + 每源之间固定间隔 + 同一源失败后二次重试（间隔更长）。
复用 runner.run_fetch；结果写入 data/fujian_slow_fetch.json。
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

INTERVAL = 8.0      # 源之间间隔（秒）
TIMEOUT = 180
RETRY_WAIT = 20.0  # 失败后二次重试前的等待（秒）


async def fetch_one(sid: int, name: str, slot: int) -> dict:
    for attempt in (1, 2):
        try:
            r = await asyncio.wait_for(
                run_fetch(source_id=sid, page_max=2), timeout=TIMEOUT)
            res = r["results"][0] if r["results"] else {"status": "none", "inserted": 0}
            out = {"id": sid, "name": name, **res}
            if (out.get("inserted") or 0) > 0 or attempt == 2:
                break
        except asyncio.TimeoutError:
            out = {"id": sid, "name": name, "status": "timeout", "inserted": 0}
            if attempt == 2:
                break
        except Exception as e:
            out = {"id": sid, "name": name, "status": "error", "inserted": 0,
                   "error": f"{type(e).__name__}: {str(e)[:80]}"}
            if attempt == 2:
                break
        await asyncio.sleep(RETRY_WAIT)
    print(f"[{slot:>2}] {name[:24]:<24} "
          f"{str(out.get('status')):<9} 入库 {out.get('inserted', 0)}", flush=True)
    return out


async def main():
    con = sqlite3.connect(ROOT / "data" / "news.db")
    rows = con.execute(
        "select id,name from sources where region_province='福建省' and level='district' "
        "order by id"
    ).fetchall()
    con.close()
    # 只处理此前零入库的源
    first = json.loads((ROOT / "data" / "fujian_first_fetch.json").read_text())
    zero_ids = {x["id"] for x in first if (x.get("inserted") or 0) == 0}
    todo = [(sid, name) for sid, name in rows if sid in zero_ids]
    print(f"慢速重试 {len(todo)} 个零入库源，串行，源间隔 {INTERVAL}s", flush=True)

    results = []
    for i, (sid, name) in enumerate(todo, 1):
        results.append(await fetch_one(sid, name, i))
        await asyncio.sleep(INTERVAL)

    out = ROOT / "data" / "fujian_slow_fetch.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    total = sum(x.get("inserted", 0) or 0 for x in results)
    got = sum(1 for x in results if (x.get("inserted") or 0) > 0)
    print(f"\n完成: {got}/{len(results)} 源有新增，共入库 {total} 篇 -> {out}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
