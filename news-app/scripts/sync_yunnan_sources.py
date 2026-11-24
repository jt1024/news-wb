"""把验证结果里的 list_url 同步到数据库已存在的源（2026-11-24）。

seed_sources 按 name 去重，只会新增、不会更新已存在源的 list_url —— 首抓后
若修正了栏目/协议，数据库里仍是旧值。这里按验证结果（data/yunnan_validation.json
里 detail_ok=True 的源）显式同步 base_url / list_url。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

VAL = ROOT / "data" / "yunnan_validation.json"


def main():
    val = json.loads(VAL.read_text())
    good = {r["district"]: r for r in val if r.get("detail_ok")}
    con = sqlite3.connect(ROOT / "data" / "news.db")
    cur = con.cursor()
    n = 0
    for dist, r in good.items():
        home = r.get("home_real") or r["home"]
        lu = r["final_list_url"]
        cur.execute(
            "update sources set base_url=?, list_url=? where region_province='云南省' "
            "and region_district=? and level='district'", (home, lu, dist))
        n += cur.rowcount
    con.commit()
    print(f"同步 {n} 个云南源的 base_url/list_url")
    # 复核
    rows = con.execute(
        "select region_district, list_url from sources where region_province='云南省' "
        "and level='district'").fetchall()
    mism = [d for d, lu in rows
            if d in good and good[d]["final_list_url"] != lu]
    print(f"复核不一致: {len(mism)} {mism[:5]}")
    con.close()


if __name__ == "__main__":
    main()
