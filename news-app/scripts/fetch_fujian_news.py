"""按最终新闻栏目抓取福建源（2026-11-20 最终版）。

分两组：
  * 普通组（65 个）：并发 4 抓取，源间隔 3s——这些站不触发 WAF。
  * WAF 组（8 个）：南平系 + 长泰，需先解 JS 挑战拿到放行 URL，再抓栏目，
    串行、源间隔 12s，避免频率限制。

复用 runner.run_fetch；结果写入 data/fujian_final_fetch.json。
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

CONCURRENCY = 4
TIMEOUT = 150
WAF_INTERVAL = 12.0


async def fetch_normal(rows, sem) -> list[dict]:
    async def one(row, slot):
        sid, name, base, lu = row
        async with sem:
            try:
                r = await asyncio.wait_for(run_fetch(source_id=sid, page_max=2), timeout=TIMEOUT)
                res = r["results"][0] if r["results"] else {"status": "none", "inserted": 0}
                out = {"id": sid, "name": name, "group": "normal", **res}
            except asyncio.TimeoutError:
                out = {"id": sid, "name": name, "group": "normal", "status": "timeout", "inserted": 0}
            except Exception as e:
                out = {"id": sid, "name": name, "group": "normal", "status": "error",
                       "inserted": 0, "error": f"{type(e).__name__}: {str(e)[:80]}"}
        print(f"[N{slot:>2}] {name[:22]:<22} {str(out.get('status')):<8} "
              f"入库 {out.get('inserted', 0)}", flush=True)
        return out

    sem = asyncio.Semaphore(CONCURRENCY)
    return list(await asyncio.gather(*[one(r, i) for i, r in enumerate(rows, 1)]))


async def fetch_waf(rows) -> list[dict]:
    out_all = []
    for i, (sid, name, base, lu) in enumerate(rows, 1):
        # 预热：解 WAF 挑战，把放行后的真实页面用于确认站点可达
        try:
            html, warm = wafsolve.solve(base, tries=4)
        except Exception:
            html, warm = "", ""
        try:
            r = await asyncio.wait_for(run_fetch(source_id=sid, page_max=2), timeout=TIMEOUT)
            res = r["results"][0] if r["results"] else {"status": "none", "inserted": 0}
            out = {"id": sid, "name": name, "group": "waf", **res}
            if out.get("inserted"):
                out["waf_solved"] = bool(html)
        except asyncio.TimeoutError:
            out = {"id": sid, "name": name, "group": "waf", "status": "timeout", "inserted": 0}
        except Exception as e:
            out = {"id": sid, "name": name, "group": "waf", "status": "error",
                   "inserted": 0, "error": f"{type(e).__name__}: {str(e)[:80]}"}
        print(f"[W{i:>2}] {name[:22]:<22} {str(out.get('status')):<8} "
              f"入库 {out.get('inserted', 0)}", flush=True)
        out_all.append(out)
        await asyncio.sleep(WAF_INTERVAL)
    return out_all


async def main():
    normal = [tuple(r) for r in json.loads((ROOT / "data" / "fujian_todo_normal.json").read_text())]
    wafrows = [tuple(r) for r in json.loads((ROOT / "data" / "fujian_todo_waf.json").read_text())]
    print(f"普通组 {len(normal)}（并发 {CONCURRENCY}） + WAF 组 {len(wafrows)}（串行）", flush=True)
    results = await fetch_normal(normal, asyncio.Semaphore(CONCURRENCY))
    results += await fetch_waf(wafrows)
    results.sort(key=lambda x: x["id"])
    out = ROOT / "data" / "fujian_final_fetch.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    total = sum(x.get("inserted", 0) or 0 for x in results)
    got = sum(1 for x in results if (x.get("inserted") or 0) > 0)
    print(f"\n完成: {got}/{len(results)} 源有新增，共入库 {total} 篇 -> {out}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
