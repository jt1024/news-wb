"""针对「列表能解析但正文0字」的云南源，重扫栏目页找真正的新闻列表（2026-11-24）。

现象：首页解析出的是栏目导航链接（如「政府信息公开指南」），点进去是栏目介绍页，
正文为空 —— 说明拿到的是目录页而非新闻列表页。

对策：把首页/栏目页里所有形如
  /<x>xrmzf/c<数字>/pc/list.html
  /<x>xrmzf/c<数字>/pc/index.html
  /<x>xrmzf/<栏目>/pc/list.html
的栏目页全部收集起来，逐个用 Fetcher 实测（要求条目 >=5 且详情正文 >=100 字），
取命中的第一个作为 list_url。

结果写回 data/yunnan_validation.json。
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

# 栏目页形态：pc/list.html、pc/index.html、channels/N.html、/d<N>/
LIST_PAT = re.compile(
    r"(/[a-z0-9]+xrmzf/c\d+/pc/(?:list|index)\.html"
    r"|/[a-z0-9]+xrmzf/[a-z0-9]+/(?:pc/(?:list|index)\.html|index\.html)"
    r"|/channels/\d+\.html|/d\d+/|/index_\d+\.html)", re.I)
SEM = asyncio.Semaphore(5)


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


async def probe(u: str, tmpl: dict) -> tuple[int, int]:
    s = Source(**{**tmpl, "list_url": u})
    f = Fetcher(s)
    try:
        items = await f.fetch_list(max_items=25)
    except Exception:
        return 0, 0
    if len(items) < 5:
        return 0, 0
    best = 0
    for it in items[:3]:
        u2 = getattr(it, "url", "") or ""
        if not u2:
            continue
        try:
            d = await f.fetch_detail(u2)
            n = len(getattr(d, "content_text", "") or "")
            best = max(best, n)
            if best >= 100:
                break
        except Exception:
            pass
    return len(items), best


async def redo(r: dict) -> dict:
    out = dict(r)
    out["final_list_url"] = ""
    out["items"] = 0
    out["detail_ok"] = False
    out["detail_len"] = 0
    out["reason"] = ""
    # 优先用导航表里的最新域名（fix_yunnan_hosts.py 实测可达的）
    try:
        _nav = json.loads((ROOT / "data" / "yunnan_nav.json").read_text())
        home = _nav.get(r["district"]) or r.get("home_real") or r["home"]
    except Exception:
        home = r.get("home_real") or r["home"]
    try:
        real, html = curl_auto(home)
    except Exception as e:
        out["reason"] = f"首页取回失败 {type(e).__name__}"
        return out
    core = core_host(real)
    cands: list[str] = []
    seen = set()
    for m in re.finditer(r"href=[\"']([^\"'#]+)[\"']", html):
        u = urljoin(real, m.group(1))
        if u in seen or not u.startswith("http"):
            continue
        if core not in core_host(u):
            continue
        if LIST_PAT.search(u):
            seen.add(u)
            cands.append(u)
    # 也扫页面里出现的 pc/list.html 字面量
    for m in re.finditer(r"['\"](/[a-z0-9]+xrmzf/[a-z0-9]+/pc/list\.html)['\"]", html):
        u = urljoin(real, m.group(1))
        if u not in seen:
            seen.add(u)
            cands.append(u)
    if not cands:
        out["reason"] = "首页无栏目页候选"
        return out
    tmpl = dict(name=r["name"], region_province="云南省", region_city=r["city"],
                region_district=r["district"], region_org="", region_area="",
                level="district", base_url=real, fetch_type="html",
                selector_config={}, enabled=1)
    best = (0, 0, "")
    async with SEM:
        for u in cands[:22]:
            n, dl = await probe(u, tmpl)
            if dl >= 100 and n > best[0]:
                best = (n, dl, u)
                if n >= 15 and dl >= 300:
                    break
    if best[2]:
        out.update(final_list_url=best[2], items=best[0], detail_ok=True,
                   detail_len=best[1], reason="")
    else:
        out["reason"] = f"栏目候选 {len(cands)} 个均无正文"
    return out


async def main():
    data = json.loads(VAL.read_text())
    targets = [r for r in data if not r.get("detail_ok")]
    print(f"重扫栏目 {len(targets)} 个源", flush=True)
    results = []
    for r in targets:
        v = await redo(r)
        results.append(v)
        mark = "OK " if v["detail_ok"] else "   "
        print(f"{mark}{v['city'][:6]:<7}{v['district'][:12]:<13} {v['items']:>3}条 "
              f"{v['detail_len']:>5}字 {v['final_list_url'][:52]} {v['reason'][:22]}", flush=True)
    by = {(r["city"], r["district"]): r for r in results}
    for r in data:
        if (r["city"], r["district"]) in by:
            r.update(by[(r["city"], r["district"])])
    VAL.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = sum(1 for r in data if r["detail_ok"])
    print(f"\n最终通过: {ok}/{len(data)}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
