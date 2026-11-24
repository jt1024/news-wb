"""由验证结果生成云南源模块（2026-11-24）。

输入 data/yunnan_validation.json（Fetcher 实测通过：列表可解析 + 详情正文非空），
输出 app/crawler/yunnan_sources.py，并同步 http-only 白名单需求到 base.py 的
HTTP_ONLY_HOSTS（https 不可达的域名必须留在 http）。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

VAL = ROOT / "data" / "yunnan_validation.json"
OUT = ROOT / "app" / "crawler" / "yunnan_sources.py"


def main():
    data = json.loads(VAL.read_text())
    good = [r for r in data if r.get("detail_ok")]
    lines = [
        '"""云南省区市县门户源（2026-11-24 接入）。',
        "",
        "覆盖 16 个州市/自治州下的区市县。沿用 SHANDONG/GUANGDONG/HAINAN/",
        "MUNICIPAL_DISTRICT/FUJIAN 的隔离设计：",
        "  * level=district，region_province=云南省，region_city=规范州市/自治州，",
        "    region_district=规范区县（与 app/data/regions.json 一致）；",
        "  * region_org / region_area 留空。",
        "",
        "域名来源（全部经官方页面核对）：",
        "  * 云南省政府门户 www.yn.gov.cn「网站导航」页；",
        "  * 各州市自治州门户的「县市区网站」导航；",
        "  * 各州政府网站年度报表/招聘公告等官方汇总表（如临沧州、大理州、",
        "    普洱市、文山州、曲靖市教育局/人社局公告）——这是最可靠的域名来源；",
        "  * 拼音规律批量探测 + 人工核对补充。",
        "",
        f"共 {len(good)} 源经项目 Fetcher 实测：列表可解析、详情正文非空。",
        "",
        "特殊配置：",
        "  * 绝大多数云南政务站仅支持 http（https 端口无响应或握手失败），",
        "    已按实测可达协议登记 base.Fetcher.HTTP_ONLY_HOSTS；",
        "  * 大理/楚雄等站的列表页数据放在内嵌 JS 块（var articleList = [...]），",
        "    DOM 锚文本为空，由 base.Fetcher._parse_embedded_json_list 兜底提取。",
        '"""',
        "from __future__ import annotations",
        "",
        "YUNNAN_SOURCES = [",
    ]
    for r in good:
        home = r.get("home_real") or r["home"]
        lu = r["final_list_url"]
        lines += [
            "    {",
            f'        "name": "{r["name"]}",',
            '        "region_province": "云南省",',
            f'        "region_city": "{r["city"]}",',
            f'        "region_district": "{r["district"]}",',
            '        "region_org": "",',
            '        "region_area": "",',
            '        "level": "district",',
            f'        "base_url": "{home}",',
            f'        "list_url": "{lu}",',
            '        "fetch_type": "html",',
            '        "selector_config": {},',
            "    },",
        ]
    lines += ["]", ""]
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"生成 {len(good)} 源 -> {OUT.relative_to(ROOT)}")

    # 需要进 http-only 白名单的域名
    hosts = sorted({urlparse(r["final_list_url"]).netloc for r in good
                    if r["final_list_url"].startswith("http://")})
    json.dump(hosts, open(ROOT / "data" / "yunnan_http_hosts.json", "w"),
              ensure_ascii=False, indent=1)
    print(f"http-only 域名 {len(hosts)} 个 -> data/yunnan_http_hosts.json")

    from collections import Counter
    for city, n in Counter(r["city"] for r in good).most_common():
        print(f"  {city}: {n}")


if __name__ == "__main__":
    main()
