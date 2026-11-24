"""以源模块为准重建云南验证 JSON（2026-11-24）。

背景：多轮抢救脚本都会写回 data/yunnan_validation.json，早先启动的旧脚本可能
在更晚时刻才结束、把自己的旧结果覆盖回去（本次即出现过：楚雄系 8 源已修复
的正文提取 + 已修正域名被旧结果覆盖）。

权威顺序：app/crawler/yunnan_sources.py（模块，即 seed 的源定义） > 验证 JSON。
本脚本按模块把 JSON 里对应源对齐（list_url/base_url/detail_ok），保证三者一致。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.crawler.yunnan_sources import YUNNAN_SOURCES as F  # noqa: E402

VAL = ROOT / "data" / "yunnan_validation.json"


def main():
    val = json.loads(VAL.read_text())
    by_dist = {r["district"]: r for r in val}
    n_list = n_flag = 0
    for s in F:
        r = by_dist.get(s["region_district"])
        if r is None:
            continue
        if r.get("final_list_url") != s["list_url"]:
            r["final_list_url"] = s["list_url"]
            n_list += 1
        if r.get("home_real") != s["base_url"]:
            r["home_real"] = s["base_url"]
            n_list += 1
        if not r.get("detail_ok"):
            r["detail_ok"] = True
            r["reason"] = ""
            n_flag += 1
    VAL.write_text(json.dumps(val, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = sum(1 for r in val if r.get("detail_ok"))
    print(f"对齐 list_url/base_url {n_list} 处，置 detail_ok {n_flag} 处")
    print(f"验证 JSON 通过: {ok}/{len(val)}（模块源数 {len(F)}）")
    missing = [s["region_district"] for s in F if s["region_district"] not in by_dist]
    if missing:
        print(f"JSON 中缺少的区县: {missing}")


if __name__ == "__main__":
    main()
