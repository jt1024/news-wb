"""福建 83 区县门户探测辅助模块（2026-11-20）。

提供 curl / curl_auto / count_items / NEWS_URL 等工具函数，供
discover_fujian.py 与 rescue_fujian.py 复用（与 discover_municipal.py 同结构）。
"""
from __future__ import annotations

import re
import ssl
import urllib.request
from urllib.parse import urljoin, urlparse

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

COL_PAT = re.compile(r"要闻动态|政务动态|政务要闻|今日[^\s<]{0,6}|要闻|新闻动态|工作动态|最新动态|本地新闻|新闻|头条|动态")
NEWS_URL = re.compile(r"(t20\d{6}_\d+|/20\d{6}/|/20\d\d-\d\d/|\d{6,}_\d+\.s?html|content_\d+|/content/|/art/\d+|post_\d+|\.s?html?$)")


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
    """返回 (实际可用 url, html)；先试给定协议，失败换另一种。"""
    p = urlparse(url)
    alts = [url]
    alt = ("http://" if p.scheme == "https" else "https://") + p.netloc + (p.path or "/")
    alts.append(alt)
    last = None
    for u in alts:
        try:
            return u, curl(u)
        except Exception as e:
            last = e
    raise last


def find_columns(home: str, base: str) -> list[tuple[str, str]]:
    seen, out = set(), []
    for m in re.finditer(r'<a[^>]+href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', home, re.S):
        href = m.group(1)
        text = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if href in seen or not text or not COL_PAT.search(text) or len(text) > 24:
            continue
        url = urljoin(base, href)
        if not url.startswith("http"):
            continue
        seen.add(href)
        out.append((text, url))
    out.sort(key=lambda x: (0 if re.search(r"要闻动态|政务动态|政务要闻|新闻动态|要闻", x[0]) else 1))
    return out[:10]


def count_items(html: str, base: str) -> int:
    urls = set()
    for m in re.finditer(r'href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html, re.S):
        href = m.group(1)
        text = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if len(text) < 8:
            continue
        u = urljoin(base, href)
        if NEWS_URL.search(u) and not re.search(r"index\.(s?html?|php)$", u):
            urls.add(u)
    return len(urls)
