"""求解南平系站点 WAF 的 JS 动态挑战（2026-11-20）。

背景：福建部分区县站点（延平/建阳/松溪/政和/邵武/建瓯等）在请求时返回
974 字节的壳页，内含一个每次都不同的混淆 JS 挑战函数（函数名与混淆串随机
生成，形如 xFC(27,"","") / iF4(yX,dn,GV)）。其真实逻辑是把一段字符串解码后
执行，通常为 `window.open(tN+"?LMCL=XXX"+VK,"_self")`——即带一个一次性查询
参数重新访问首页即放行。

做法：用 quickjs 模拟最小浏览器环境（window.open / location / document.cookie
/ setTimeout），执行挑战脚本捕获它要打开的 URL，再带着该 URL 请求一次拿到真实
页面。若首页仍被拦，则从真实页面里提取栏目 URL。

用法：solve(host) -> (真实页面HTML, 实际可用URL) 或 (None, None)
"""
from __future__ import annotations

import re
import ssl
import urllib.request

import quickjs

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

SHIM = """
var __url = '';
var __ck = '';
var __nav = { userAgent: '%(ua)s', appName: 'Netscape', appVersion: '5.0',
              platform: 'MacIntel', language: 'zh-CN', languages: 'zh-CN,zh',
              cookieEnabled: true, onLine: true, webdriver: false,
              plugins: { length: 0 }, mimeTypes: { length: 0 } };
var navigator = __nav;
var screen = { width: 1440, height: 900, availWidth: 1440, availHeight: 860,
               colorDepth: 24, pixelDepth: 24 };
var location = { href: '%(url)s', hostname: '%(host)s', protocol: 'http:',
                 pathname: '/', search: '', hash: '',
                 replace: function(u){ __url = u; }, assign: function(u){ __url = u; },
                 reload: function(){} };
var document = {
  cookie: '', referrer: '', title: '', domain: '%(host)s', readyState: 'complete',
  set cookie(v){ __ck = v; }, get cookie(){ return __ck; },
  createElement: function(){ return { style: {}, setAttribute: function(){},
                                     appendChild: function(){}, getContext: function(){ return {}; } }; },
  getElementsByTagName: function(){ return []; },
  querySelector: function(){ return null; }, querySelectorAll: function(){ return []; },
  getElementById: function(){ return null; },
  addEventListener: function(){}, body: { appendChild: function(){} },
  head: { appendChild: function(){} }
};
var window = this;
window.window = window;
window.document = document;
window.navigator = navigator;
window.location = location;
window.open = function(u, t){ __url = u; return null; };
var __stc = 0;
function setTimeout(fn, ms){ if (typeof fn === 'string' && __stc++ < 5) { eval(fn); } }
function setInterval(fn, ms){ }
function clearTimeout(){}
function clearInterval(){}
function alert(){}
function confirm(){ return true; }
"""


def http_get(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def is_challenge(html: str) -> bool:
    return len(html) < 3000 and ("<script" in html and ("xFC(" in html or "window.open" in html
                                                 or re.search(r"function\s+\w+\(\w+,", html)))


def solve_js(html: str, page_url: str) -> str:
    """执行挑战脚本，返回它想打开的 URL（相对或绝对）。"""
    from urllib.parse import urljoin, urlparse
    m = re.search(r"<script>(.*?)</script>", html, re.S)
    if not m:
        return ""
    script = m.group(1)
    host = urlparse(page_url).netloc
    ctx = quickjs.Context()
    ctx.eval(SHIM % {"ua": UA, "url": page_url, "host": host})
    try:
        ctx.eval(script)
    except Exception:
        pass
    target = ctx.eval("__url") or ""
    if target and not target.startswith("http"):
        target = urljoin(page_url, target)
    return target


def solve(host: str, path: str = "/", tries: int = 3) -> tuple[str | None, str | None]:
    """返回 (真实页面HTML, 实际URL)。失败返回 (None, None)。"""
    base = f"http://{host}{path}"
    url = base
    for _ in range(tries):
        try:
            html = http_get(url)
        except Exception:
            return None, None
        if not is_challenge(html):
            return html, url
        target = solve_js(html, url)
        if not target:
            return None, None
        url = target
    return None, None


def extract_column(html: str, base: str) -> str:
    """从真实首页提取新闻栏目段，返回候选栏目 URL 列表中的第一个。"""
    from urllib.parse import urljoin
    segs: dict[str, str] = {}
    for m in re.finditer(r"<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", html, re.S):
        href, text = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if "/cms/html/" not in href or not text:
            continue
        seg = href.split("/cms/html/")[1].split("/")[0]
        segs.setdefault(seg, urljoin(base, href.rsplit("/", 1)[0] + "/"))
    # 优先含 rmzf（人民政府）的段
    for seg in sorted(segs, key=lambda s: (0 if "rmzf" in s else 1)):
        return segs[seg]
    return ""


if __name__ == "__main__":
    import sys
    hosts = sys.argv[1:] or [
        "www.ypzf.gov.cn", "www.fjjy.gov.cn", "www.songxi.gov.cn",
        "www.zhenghe.gov.cn", "www.shaowu.gov.cn", "www.jo.gov.cn",
    ]
    for h in hosts:
        html, url = solve(h)
        if html:
            print(f"{h:<22} OK len={len(html):>7} url={url}")
            print(f"{'':22} 栏目候选: {extract_column(html, url)}")
        else:
            print(f"{h:<22} 仍失败")
