"""抢救验证失败的云南源（2026-11-23）。

首轮 validate_yunnan.py 失败的源，用三招依次尝试：
  1. 首页重取（部分站点首轮是并发太高被拒，单独重试即恢复）；
  2. 用「首页提取的候选栏目」再试一遍——首轮可能因首页未解析出栏目而失败；
  3. 支持 /xxxrmzf/c<id>/pc/list.html 这类新 CMS 栏目模式。

结果合并写回 data/yunnan_validation.json。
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

VAL = ROOT / "data" / "yunnan_validation.json"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

# 新闻类栏目（含 pc/list.html、channels/、/d<x>/ 等各种形态）
COL_PAT = re.compile(
    r"(gzdt|xwdt|ywdt|jrdt|xwzx|bmdt|xzdt|mzdt|dongtai|news|yaowen|"
    r"pc/list\.html|channels/|/d\d+|/xw|/zdyw|/yxdt|/jrdt)", re.I)
TEXT_NEWS = re.compile(
    r"(政务动态|新闻动态|时政要闻|工作动态|部门动态|乡镇动态|县区要闻|要闻|动态|新闻|资讯)")
DOC_PAT = re.compile(
    r"(tzgg|gsgg|zcwj|zcfg|xxfb|gggs|notice|ndbg|zcjd|ghjh|zdgz|zfwj|"
    r"xxgkml|/gk/|/gkml)", re.I)
SEM = asyncio.Semaphore(6)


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


def candidates(html: str, base: str) -> list[str]:
    core = core_host(base)
    out, seen = [], set()
    for m in re.finditer(r"<a[^>]+href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", html, re.S):
        href = m.group(1)
        text = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        u = urljoin(base, href)
        if not u.startswith("http") or core not in core_host(u) or u in seen:
            continue
        if re.search(r"\.(pdf|doc|docx|xls|xlsx|zip)$", u):
            continue
        if DOC_PAT.search(u):
            continue
        if not (COL_PAT.search(u) or TEXT_NEWS.search(text)):
            continue
        if len(text) > 20:
            continue
        seen.add(u)
        out.append(u)
    return out[:16]


async def try_verify(r: dict) -> dict:
    out = dict(r)
    out["final_list_url"] = ""
    out["final_column"] = ""
    out["items"] = 0
    out["detail_ok"] = False
    out["detail_len"] = 0
    out["reason"] = ""
    home = r.get("home_real") or r["home"]
    try:
        real, html = curl_auto(home)
    except Exception as e:
        out["reason"] = f"首页取回失败 {type(e).__name__}"
        return out
    out["home_real"] = real
    cands = [(1, real)] + [(0, u) for u in candidates(html, real)]
    tmpl = dict(name=r["name"], region_province="云南省", region_city=r["city"],
                region_district=r["district"], region_org="", region_area="",
                level="district", base_url=real, fetch_type="html",
                selector_config={}, enabled=1)
    async with SEM:
        for prio, u in cands[:14]:
            s = Source(**{**tmpl, "list_url": u})
            f = Fetcher(s)
            try:
                items = await f.fetch_list(max_items=25)
            except Exception:
                continue
            if len(items) < 5:
                continue
            detail_len = 0
            for it in items[:3]:
                u2 = getattr(it, "url", "") or ""
                if not u2:
                    continue
                try:
                    d = await f.fetch_detail(u2)
                    detail_len = len(getattr(d, "content_text", "") or "")
                    if detail_len >= 100:
                        break
                except Exception:
                    pass
            if detail_len >= 100:
                out.update(final_list_url=u, final_column=u.replace(real, ""),
                           items=len(items), detail_ok=True, detail_len=detail_len)
                return out
            out["reason"] = f"列表{len(items)}条但正文仅{detail_len}字"
    if not out["reason"]:
        out["reason"] = "候选列表均<5条或详情无正文"
    return out


async def main():
    data = json.loads(VAL.read_text())
    fails = [r for r in data if not r.get("detail_ok")]
    print(f"抢救 {len(fails)} 个失败源", flush=True)
    results = []
    for r in fails:
        v = await try_verify(r)
        results.append(v)
        mark = "OK " if v["detail_ok"] else "   "
        print(f"{mark}{v['city'][:6]:<7}{v['district'][:12]:<13} {v['items']:>3}条 "
              f"{v['detail_len']:>5}字 {v['final_list_url'][:50]} {v['reason'][:20]}", flush=True)
    by = {(r["city"], r["district"]): r for r in results}
    for r in data:
        if (r["city"], r["district"]) in by:
            r.update(by[(r["city"], r["district"])])
    VAL.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = sum(1 for r in data if r["detail_ok"])
    print(f"\n最终通过: {ok}/{len(data)}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
