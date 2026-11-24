"""用真实 Fetcher 验证云南 129 区县候选源并直接定位新闻栏目（2026-11-23）。

与福建的教训对应，本脚本一步到位：
  * list_url 不再用首页（首页多为信息孤岛/JS 渲染），而是从首页提取候选栏目；
  * 排除「信息公开/文件公告」类目录（tzgg/gsgg/zwgk/zfxxgkml 等），
    优先「政务动态/新闻动态/XX要闻/工作动态」类（gzdt/xwdt/yaowen/bmdt/xzdt）；
  * 过滤外站链接（省/州门户、党报等），避免抓到别处新闻；
  * 要求 Fetcher 解析出 >=5 条且首条详情正文 >=100 字。

输入 data/yunnan_nav.json，输出 data/yunnan_validation.json。
"""
from __future__ import annotations

import asyncio
import json
import re
import ssl
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.crawler.base import Fetcher  # noqa: E402
from app.models import Source  # noqa: E402

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

NAV = json.loads((ROOT / "data" / "yunnan_nav.json").read_text())
REG = json.loads((ROOT / "app" / "data" / "regions.json").read_text())

# 文件/公告类，排除
DOC_PAT = re.compile(
    r"(tzgg|gsgg|zcwj|zwgk\w*|zfxxgkml|zcfg|xxfb|gggs|notice|document|"
    r"zwxxgk|xxgk$|/xxgk/|ndbg|zcjd|jdjh|ghjh|zdgz|zfwj)", re.I)
# 新闻动态类，优先
NEWS_PAT = re.compile(
    r"(gzdt|xwdt|ywdt|jrdt|jrxx|xwzx|bmdt|xzdt|mzdt|zdjt|"
    r"zwdt|ywxx|yaowen|dongtai|news|dt/)", re.I)
TEXT_NEWS = re.compile(
    r"(政务动态|新闻动态|本地新闻|时政要闻|工作动态|部门动态|乡镇动态|"
    r"县区要闻|今日|要闻|资讯|新闻|动态|要闻聚焦)")
# 明显不是新闻源的栏目
SKIP_PAT = re.compile(
    r"(leader|leaders|ldzc|zcjd|policy|zcfg|zwgk|xxgk|zcwj|hdjl|"
    r"lyhd|zcml|gkml|bmgk|xxgkml|wjk|gkzl|search|sites|map|sitemap)", re.I)

SEM = asyncio.Semaphore(8)


def curl(url: str, timeout: int = 18) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as resp:
        data = resp.read()
    for enc in ("utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="ignore")


def curl_auto(url: str) -> tuple[str, str]:
    p = urlparse(url)
    alts = [url]
    alts.append(("http://" if p.scheme == "https" else "https://") + p.netloc + (p.path or "/"))
    last = None
    for u in alts:
        try:
            return u, curl(u)
        except Exception as e:
            last = e
    raise last


def core_host(url: str) -> str:
    h = urlparse(url).netloc.lower()
    parts = [p for p in h.split(".") if p not in ("www", "")]
    return ".".join(parts[-3:]) if len(parts) >= 3 else h


def candidates(html: str, base: str) -> list[tuple[int, str]]:
    """从首页提取候选栏目（限本站，新闻类优先）。"""
    core = core_host(base)
    out: list[tuple[int, str]] = []
    seen = set()
    for m in re.finditer(r"<a[^>]+href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", html, re.S):
        href = m.group(1)
        text = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        u = urljoin(base, href)
        if not u.startswith("http") or core not in core_host(u) or u in seen:
            continue
        if re.search(r"\.(pdf|doc|docx|xls|xlsx|zip)$", u):
            continue
        if DOC_PAT.search(u) or SKIP_PAT.search(u):
            continue
        if not text or len(text) > 20:
            continue
        prio = 1
        if NEWS_PAT.search(u) or TEXT_NEWS.search(text):
            prio = 0
        seen.add(u)
        out.append((prio, u))
    out.sort(key=lambda x: x[0])
    return out[:16]


async def try_list(f: Fetcher):
    try:
        return await f.fetch_list(max_items=25)
    except Exception:
        return []


async def verify(r: dict) -> dict:
    out = {**r, "final_list_url": "", "final_column": "", "items": 0,
           "detail_ok": False, "detail_len": 0, "reason": ""}
    home = r["home"]
    try:
        real, html = curl_auto(home)
    except Exception as e:
        out["reason"] = f"首页取回失败 {type(e).__name__}"
        return out
    out["home_real"] = real

    cands = candidates(html, real)
    # 首页本身也作为一个候选（有些站首页即列表）
    order = [(1, real)] + cands
    tmpl = dict(name=r["name"], region_province="云南省", region_city=r["city"],
                region_district=r["district"], region_org="", region_area="",
                level="district", base_url=real, fetch_type="html",
                selector_config={}, enabled=1)
    async with SEM:
        for prio, u in order[:14]:
            s = Source(**{**tmpl, "list_url": u})
            f = Fetcher(s)
            items = await try_list(f)
            if len(items) < 5:
                continue
            detail_ok, detail_len = False, 0
            for it in items[:2]:
                u2 = getattr(it, "url", "") or ""
                if not u2:
                    continue
                try:
                    d = await f.fetch_detail(u2)
                    detail_len = len(getattr(d, "content_text", "") or "")
                    if detail_len >= 100:
                        detail_ok = True
                        break
                except Exception:
                    pass
            if detail_ok:
                out.update(final_list_url=u, final_column=u.replace(real, ""),
                           items=len(items), detail_ok=True, detail_len=detail_len)
                return out
            out["reason"] = f"列表{len(items)}条但正文仅{detail_len}字"
    if not out["reason"]:
        out["reason"] = "候选列表均<5条或详情无正文"
    return out


async def main():
    targets = []
    for p in REG["provinces"]:
        if p["name"] != "云南省":
            continue
        for c in p.get("cities", []):
            for x in c.get("districts", []):
                d = x["name"]
                home = NAV.get(d)
                if not home:
                    continue
                targets.append({
                    "province": "云南省", "name": f"云南省{d}人民政府",
                    "city": c["name"], "district": d, "level": "district",
                    "home": home, "status": "fail", "home_real": "",
                    "list_url": "", "column": "", "items": 0, "note": "",
                })
    print(f"待验证 {len(targets)} 个云南区县源", flush=True)
    results = []
    for r in targets:
        v = await verify(r)
        results.append(v)
        mark = "OK " if v["detail_ok"] else "   "
        print(f"{mark}{v['city'][:6]:<7}{v['district'][:12]:<13} {v['items']:>3}条 "
              f"{v['detail_len']:>5}字 {v['final_list_url'][:52]} {v['reason'][:24]}", flush=True)
    (ROOT / "data" / "yunnan_validation.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    good = [v for v in results if v["detail_ok"]]
    print(f"\n通过: {len(good)}/{len(results)}", flush=True)
    from collections import Counter
    for city, n in Counter(v["city"] for v in good).items():
        tot = sum(1 for v in results if v["city"] == city)
        print(f"  {city}: {n}/{tot}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
