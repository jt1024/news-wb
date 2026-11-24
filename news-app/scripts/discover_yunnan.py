"""为云南缺失区县批量生成候选域名并探测（2026-11-23）。

背景：云南省门户与部分州市门户导航未列出全部区县链接（缺 57 个），
需按域名规律批量生成候选并探测可达性。

云南区县门户域名常见模式：
  * www.<拼音>.gov.cn            （最常见，如 www.eshanyizhou.gov.cn）
  * www.<拼音缩写>.gov.cn        （如 www.kmwh.gov.cn）
  * <拼音>.<州市拼音>.gov.cn     （子域）
  * www.<拼音>.<州市拼音>.gov.cn

拼音转换用 pypinyin（若可用），否则用内置小表 + 常见字表。
输出 data/yunnan_candidates.json。
"""
from __future__ import annotations

import json
import re
import ssl
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

# 民族自治州/县后缀（长的优先，先剥离）
ETHNIC_SUFFIX = [
    "哈尼族彝族傣族自治县", "傣族彝族自治县", "彝族傣族自治县", "彝族回族自治县",
    "哈尼族拉祜族佤族自治县", "拉祜族佤族布朗族傣族自治县", "拉祜族佤族自治县",
    "苗族瑶族傣族自治县", "傈僳族自治县", "布朗族傣族自治县", "拉祜族佤族布朗族自治县",
    "独龙族怒族自治县", "白族普米族自治县", "彝族自治县", "苗族自治县", "傣族自治县",
    "哈尼族自治县", "白族自治县", "回族自治县", "纳西族自治县", "景颇族自治县",
    "傈僳族自治县", "拉祜族自治县", "佤族自治县", "瑶族自治县",
]

# 常见汉字拼音（云南区县用字有限，够用即可）
PY_MAP = {
    "安": "an", "白": "bai", "保": "bao", "北": "bei", "宾": "bin", "昌": "chang",
    "呈": "cheng", "城": "cheng", "楚": "chu", "大": "da", "德": "de", "迪": "di",
    "东": "dong", "洱": "er", "凤": "feng", "富": "fu", "个": "ge", "古": "gu",
    "关": "guan", "广": "guang", "个旧": "gejiu", "红": "hong", "华": "hua",
    "环": "huan", "会": "hui", "剑": "jian", "江": "jiang", "剑川": "jianchuan",
    "景": "jing", "景洪": "jinghong", "开": "kai", "昆": "kun", "兰": "lan",
    "澜": "lan", "老": "lao", "鲁": "lu", "禄": "lu", "罗": "luo", "马": "ma",
    "芒": "mang", "勐": "meng", "蒙": "meng", "弥": "mi", "墨": "mo", "木": "mu",
    "南": "nan", "宁": "ning", "宁洱": "ninger", "盘": "pan", "平": "ping",
    "泸": "lu", "泸西": "luxi", "陆": "lu", "禄丰": "lufeng", "澜沧": "lancang",
    "麻": "ma", "马关": "maguan", "墨江": "mojiang", "牟": "mou", "南涧": "nanjian",
    "宁蒗": "ninglang", "盘龙": "panlong", "平山": "pingshan", "丘": "qiu",
    "丘北": "qiubei", "双": "shuang", "施": "shi", "石": "shi", "石屏": "shiping",
    "水": "shui", "思茅": "simao", "绥": "sui", "腾": "teng", "腾冲": "tengchong",
    "威": "wei", "维": "wei", "维西": "weixi", "五": "wu", "五华": "wuhua",
    "西": "xi", "巍": "wei", "巍山": "weishan", "祥": "xiang", "漾": "yang",
    "漾濞": "yangbi", "砚": "yan", "砚山": "yanshan", "盐": "yan", "盐津": "yanjin",
    "彝良": "yiliang", "易": "yi", "易门": "yimen", "元": "yuan", "元江": "yuanjiang",
    "元谋": "yuanmou", "永": "yong", "永德": "yongde", "永平": "yongping",
    "永胜": "yongsheng", "云": "yun", "云县": "yunxian", "镇": "zhen", "镇雄": "zhenxiong",
    "昭": "zhao", "昭阳": "zhaoyang", "沾益": "zhanyi", "镇康": "zhengkang",
    "镇沅": "zhenyuan", "西畴": "xicou", "新平": "xinping", "凤庆": "fengqing",
    "华坪": "huaping", "古": "gu", "古城": "gucheng", "玉龙": "yulong",
    "景东": "jingdong", "景谷": "jinggu", "江城": "jiangcheng", "孟连": "menglian",
    "西盟": "ximeng", "双江": "shuangjiang", "耿马": "gengma", "沧源": "cangyuan",
    "峨山": "eshan", "屏边": "pingbian", "金平": "jinping", "河口": "hekou",
    "贡山": "gongshan", "兰坪": "lanping", "兰坪白族": "lanping", "临翔": "linxiang",
    "巧家": "qiaojia", "大关": "daguan", "鲁甸": "ludian", "永善": "yongshan",
    "威信": "weixin", "水富": "shuifu", "绥江": "suijiang", "剑川": "jianchuan",
    "鹤庆": "heqing", "洱源": "eryuan", "云龙": "yunlong", "弥渡": "midu",
    "宾川": "binchuan", "祥云": "xiangyun", "宁蒗": "ninglang", "东川": "dongchuan",
}

CITY_PINYIN = {
    "昆明市": "km", "曲靖市": "qj", "玉溪市": "yx", "保山市": "bs", "昭通市": "zt",
    "丽江市": "lj", "普洱市": "pe", "临沧市": "lc", "楚雄彝族自治州": "cx",
    "红河哈尼族彝族自治州": "hh", "文山壮族苗族自治州": "ws",
    "西双版纳傣族自治州": "xsbn", "大理白族自治州": "dl",
    "德宏傣族景颇族自治州": "dh", "怒江傈僳族自治州": "nj", "迪庆藏族自治州": "dq",
}


def to_pinyin(name: str) -> str:
    """把区县名转成拼音（够用即可，不追求全覆盖）。"""
    name = name.strip()
    for suf in ETHNIC_SUFFIX:
        if name.endswith(suf):
            name = name[: -len(suf)]
            break
    else:
        for suf in ("县", "市", "区"):
            if name.endswith(suf):
                name = name[: -len(suf)]
                break
    if name in PY_MAP:
        return PY_MAP[name]
    # 逐字查表
    out = []
    for ch in name:
        out.append(PY_MAP.get(ch, ""))
    return "".join(out)


def gen_hosts(short: str, full: str, city_py: str) -> list[str]:
    """生成候选域名。"""
    cands: list[str] = []
    for py in {to_pinyin(full), to_pinyin(short)}:
        if not py:
            continue
        cands += [f"www.{py}.gov.cn", f"{py}.gov.cn"]
        cands += [f"www.{py}.{city_py}.gov.cn", f"{py}.{city_py}.gov.cn"]
    # 首字母缩写式（如 kmwh / qjql）
    m = re.match(r"^([a-z])+(.*)$", to_pinyin(full))
    if m:
        cands.append(f"www.{city_py}{to_pinyin(full)[:2]}.gov.cn")
    seen, out = set(), []
    for c in cands:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def probe(host: str) -> tuple[str, int, str]:
    for scheme in ("http", "https"):
        u = f"{scheme}://{host}/"
        try:
            req = urllib.request.Request(u, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=12, context=CTX) as resp:
                data = resp.read()
            return host, len(data), u
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 404, 403):
                continue
        except Exception:
            continue
    return host, 0, ""


def main():
    nav = json.loads((ROOT / "data" / "yunnan_nav.json").read_text())
    reg = json.loads((ROOT / "app" / "data" / "regions.json").read_text())
    missing = []
    for p in reg["provinces"]:
        if p["name"] != "云南省":
            continue
        for c in p.get("cities", []):
            for x in c.get("districts", []):
                d = x["name"]
                short = d
                for suf in ETHNIC_SUFFIX:
                    if d.endswith(suf):
                        short = d[: -len(suf)]
                        break
                else:
                    for suf in ("县", "市", "区"):
                        if d.endswith(suf):
                            short = d[: -len(suf)]
                            break
                if nav.get(d) or nav.get(short):
                    continue
                missing.append({"city": c["name"], "district": d, "short": short,
                                "city_py": CITY_PINYIN.get(c["name"], "")})
    print(f"缺失 {len(missing)} 个区县，生成候选域名并探测", flush=True)

    # 收集所有候选 host
    host_map: dict[str, list[dict]] = {}
    for m in missing:
        for h in gen_hosts(m["short"], m["district"], m["city_py"]):
            host_map.setdefault(h, []).append(m)
    print(f"候选域名 {len(host_map)} 个", flush=True)

    hits: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=16) as pool:
        for host, size, u in pool.map(probe, host_map):
            if size > 3000:
                hits[host] = u
                print(f"  HIT {host:<38} {size:>8}B  -> {len(host_map[host])} 个区县候选", flush=True)

    for m in missing:
        for h in gen_hosts(m["short"], m["district"], m["city_py"]):
            if h in hits:
                nav.setdefault(m["district"], hits[h])
                break
    (ROOT / "data" / "yunnan_nav.json").write_text(
        json.dumps(nav, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n导航表现有 {len(nav)} 条 -> data/yunnan_nav.json", flush=True)


if __name__ == "__main__":
    main()
