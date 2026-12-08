"""抓取器基类：列表页解析 + 详情页正文提取（配置驱动 + 通用启发式兜底）。"""
import asyncio
import html
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup, NavigableString, Tag

from .. import config
from . import politeness, waf
from .pagination import page_url

log = logging.getLogger("crawler.base")


@dataclass
class ListItem:
    url: str
    title: str
    publish_time: datetime | None = None


@dataclass
class Detail:
    content_text: str = ""
    content_html: str = ""
    publish_time: datetime | None = None  # 列表页缺日期时从详情页 meta 兜底


DATE_PATTERNS = [
    r"(20\d{2})-(\d{1,2})-(\d{1,2})",
    r"(20\d{2})年(\d{1,2})月(\d{1,2})日?",
    r"(20\d{2})/(\d{1,2})/(\d{1,2})",
    r"(20\d{2})\.(\d{1,2})\.(\d{1,2})",
]

# 中央部委列表页常不显示日期，但 URL 里带发布日期：
#   /20261105/<hash>/c.html（能源局）、/202611/t20261105_123.htm（财政部/农业农村部）
#   /art/2026/9/23/art_14_123.html（医保局）
URL_DATE_PATTERNS = [
    re.compile(r"/(20\d{2})(\d{2})(\d{2})/"),
    re.compile(r"/t(20\d{2})(\d{2})(\d{2})_"),
    re.compile(r"/(20\d{2})/(\d{1,2})/(\d{1,2})/art_"),
    # 中央港澳办：/2026/11/02/ARTIxxxx.shtml（大写 ARTI，无 art_ 前缀）
    re.compile(r"/(20\d{2})/(\d{1,2})/(\d{1,2})/"),
]

DETAIL_DATE_META_RE = re.compile(
    r"pubdate|publishdate|publish_time|published_time|datepublished|docrelpubtime", re.I
)

# 版式噪音行（详情页头部/尾部的导航与排版元素，整行剔除）
NOISE_TEXT_RE = re.compile(
    r"^(?:分享到[:：].*|分享|微信扫一扫.*|扫一扫.*|打印|本站有|【打印】|【关闭】|关闭页面|关闭|"
    r"版权所有|粤ICP备|粤公网安.*|主办[:：].*|承办[:：].*|"
    r"网站地图|无障碍|长者模式|来源[:：].{0,30}|信息来源[:：].{0,30}|浏览字体.*|【浏览字体.*|"
    r"当前位置[:：].*|发布时间[:：].*|发布日期[:：].*|时间[:：].*|作者[:：]?.*|阅读人次?.*|阅读\d*|"
    r"【?字体.*|字体大小|默认|字号[:：]?.*|【?TOP】?|[】【\[\s]*|大|中|小|超大)$"
)

# 部委详情页的公文元数据表格：标签与值各占一行（药监局 XZXK-2026-xxxxx）
META_LINE_RE = re.compile(
    r"^(?:索引号|索\s*引\s*号|主题分类|标题|文号|发布机构|发文机关|发文日期|"
    r"成文日期|时效性|体裁|主题词|有效性|发布日期|发布时间)(?:[:：].*)?$"
    r"|^[A-Z]{2,}[-－]\d{4}[-－]\d+.*$"
)

# 面包屑片段（如「首页 > 要闻动态 > 潮州要闻」），出现在行首则剔除
BREADCRUMB_RE = re.compile(r"^(?:首页|要闻动态|政务动态|搜索|>$|>\s*$|\d+\s*)$")

# 孤立日期/时间行、孤立括号残留（发布时间已单独存字段，正文里无需保留）
DATE_LINE_RE = re.compile(r"^(?:】|\[|\]|20\d{2}[-/年.]\d{1,2}[-/月.]\d{1,2}日?(\s+\d{1,2}:\d{2}(:\d{2})?)?\s*)$")

# 页脚特征：启发式兜底偶尔会选中整页的版权/联系方式容器（尤其纯附件页），
# 短文本里同时出现两个以上页脚标志，就认定没有正文，交给上层抑制。
FOOTER_RE = re.compile(r"版权所有|ICP备|网站标识码|主办单位|主办[:：]|承办[:：]|联系电话[:：]|粤公网安")


def _is_footer_only(raw: str) -> bool:
    return len(raw.strip()) < 400 and len(FOOTER_RE.findall(raw)) >= 2


# 正文抽取：按 HTML 块级标签换行，行内标签文字直接拼接。
# 政务公文常把文号/带样式段落拆成大量 <span>（如 <span>京</span><span>西</span>…），
# node.get_text("\n") 会在每个文本节点间插换行，导致「京/西/民/先公/告﹝/2026」一字一行。
# 改为只有块级标签才产生换行边界，行内 span/font/a 等直接连成一行。
_BLOCK_TAGS = frozenset(
    "p div br hr h1 h2 h3 h4 h5 h6 li ul ol dl dt dd tr table thead tbody "
    "section article header footer blockquote pre center".split()
)
# 表格单元格按行保留，不被合并；td/th 之间用制表分隔，tr 之间换行
_CELL_TAGS = frozenset(("td", "th"))


def _text_from_node(node: Tag) -> str:
    """按块级结构把正文节点转成多行文本；行内 span 拼接，表格保持逐行。

    与 node.get_text("\\n") 的区别：后者在每个文本节点之间插换行，遇到被
    <span> 切碎的公文文号就一字一行。本函数只在块级边界换行。
    """
    parts: list[str] = []

    def walk(n: Tag) -> None:
        for ch in n.children:
            if isinstance(ch, NavigableString):
                parts.append(str(ch))
            elif isinstance(ch, Tag):
                if ch.name in _CELL_TAGS:
                    parts.append("\t")
                    walk(ch)
                    parts.append("\t")
                elif ch.name in _BLOCK_TAGS:
                    parts.append("\n")
                    if ch.name != "br":
                        walk(ch)
                    parts.append("\n")
                else:
                    walk(ch)

    walk(node)
    raw = "".join(parts)
    # 每个文本节点内的空白压缩；制表保留用于表格列分隔
    lines = []
    for ln in raw.split("\n"):
        ln = re.sub(r"[^\S\t]+", " ", ln).strip()
        if ln:
            lines.append(ln)
    return "\n".join(lines)


def _clean_text_lines(lines: list[str]) -> list[str]:
    """剔除噪音行：版式元素、面包屑、孤立标点与日期行。"""
    out = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if (NOISE_TEXT_RE.match(s) or BREADCRUMB_RE.match(s)
                or DATE_LINE_RE.match(s) or META_LINE_RE.match(s)):
            continue
        # 无实质内容的短行（孤立符号/分享按钮组等）
        if re.fullmatch(r"[\W_\s　]*(?:分享|微信|微博|QQ|更多)?[\W_\s　]*", s):
            continue
        if not re.search(r"[\u4e00-\u9fff]", s) and len(s) < 6:
            continue
        # 部分部委正文容器把站点域名单独渲染成一行（科技部 www.most.gov.cn）
        if re.fullmatch(r"(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:\.cn|\.com)?", s, re.I):
            continue
        # 去掉行内残留的浏览字体标记
        s = re.sub(r"【?浏览字体[:：]?[^】]*】?", "", s).strip()
        if s:
            out.append(s)
    out = _strip_leading_junk(out)
    # 部委公文表格会把标题重复渲染成一行（药监局），前几行同文只保留首次
    seen: set[str] = set()
    deduped = []
    for i, ln in enumerate(out):
        if i < 8 and len(ln) >= 8:
            if ln in seen:
                continue
            seen.add(ln)
        deduped.append(ln)
    return deduped


def _strip_leading_junk(lines: list[str], max_scan: int = 10) -> list[str]:
    """剥离正文开头的短导航残留（如栏目名「潮州要闻」）。

    正文首行通常是长标题或完整段落；开头的超短行且无句末标点的，视为导航残留。
    标题之后的短行（<12 字且无句读）多为来源/作者等元数据，若其后紧跟完整段落
    （>20 字），同样剥离（最多 4 行）。
    """
    i = 0
    for i, ln in enumerate(lines[:max_scan]):
        if len(ln) >= 12 or re.search(r"[。！？；]", ln):
            break
        i += 1
    # 标题后元数据行剥离：保留首行（标题），仅剔除其后的短元数据行
    j, skipped = i + 1, 0
    while j < len(lines) and skipped < 4:
        ln = lines[j]
        if len(ln) < 12 and not re.search(r"[。！？；：]", ln):
            j += 1
            skipped += 1
        else:
            break
    if j > i + 1 and j < len(lines) and len(lines[j]) > 20:
        return [lines[i]] + lines[j:]
    return lines[i:] if i < len(lines) else lines


def _clean_title(raw: str) -> str:
    """清洗列表页标题：剥 HTML 标签（如 <br/>）、解码实体（&quot; 等）、压缩空白。

    部分部委（交通运输部）把发布日期直接拼在链接文本尾部，标题里会拖一条
    「2026-11-06」尾巴，剥掉避免污染标题指纹与展示。
    """
    t = re.sub(r"<[^>]+>", " ", str(raw))
    t = html.unescape(t)
    t = re.sub(r"\s+", " ", t).strip()
    return re.sub(r"[\s　]*20\d{2}[-/年.]\d{1,2}[-/月.]\d{1,2}日?\s*$", "", t).strip()


# 「日期块 + 内容块」型列表项的标题容器 class。这类站（酉阳政府等）把链接
# 拍平成「18 2026.11 真标题 摘要…」：日期在 .date，真标题在 .con 的 <p>/<h*>，
# 摘要在 .con 的 <span>。直接 a.get_text() 会把三者拼成超长脏标题。
_TITLE_BLOCK_CLASSES = ("con", "content", "info", "txt", "title", "tit")
_DATE_BLOCK_CLASSES = ("date", "time", "day")


def _title_from_link(a) -> str:
    """从列表链接里提取标题：优先取结构化内容块里的标题元素。

    仅当链接内存在「日期块」时才启用结构化提取（避免误伤普通 <a>标题</a>）：
      <a><div class="date">18<span>2026.11</span></div>
          <div class="con"><p>真标题</p><span>摘要…</span></div></a>
      <a><div class="date-box">20<span>2026-11</span></div>
          <div class="title-box">真标题</div></a>
    class 支持连字符变体（date-box / title-box / con-box 等）。
    取内容块里第一个 <p>/<h*>；没有则取内容块自身文本（去掉纯数字/日期子节点）。
    取不到才回退整段文本。
    """
    def _has_class(el, names):
        # 精确匹配或 name 作为连分词前缀（date / date-box / title / title-box）
        return any(c.lower() in names or any(c.lower().startswith(n + "-") for n in names)
                   for c in (el.get("class") or []))

    children = [c for c in a.find_all(True, recursive=False)]
    date_blocks = [c for c in children if _has_class(c, _DATE_BLOCK_CLASSES)]
    if not date_blocks:
        return a.get_text()
    # 内容块：优先已知 class，其次退而求其次取任意含 <p>/<h*> 的非日期子块
    content = None
    for c in children:
        if c in date_blocks:
            continue
        if _has_class(c, _TITLE_BLOCK_CLASSES):
            content = c
            break
    if content is None:
        for c in children:
            if c in date_blocks:
                continue
            if c.find(["p", "h1", "h2", "h3", "h4", "h5", "h6"]):
                content = c
                break
    if content is not None:
        head = content.find(["p", "h1", "h2", "h3", "h4", "h5", "h6"])
        if head is not None:
            t = head.get_text(" ", strip=True)
            if t:
                return t
        # 内容块没有 p/h：拼接其文本节点与非日期子元素，排除 span 里的纯数字/年月
        parts = []
        for node in content.children:
            if getattr(node, "name", None):
                tx = node.get_text(" ", strip=True)
                if re.fullmatch(r"[\d\s.\-/年月]+", tx):
                    continue
            else:
                tx = str(node).strip()
            if tx:
                parts.append(tx)
        t = " ".join(parts).strip()
        if t:
            return t
    return a.get_text()


# 公共后缀：不能作为「父域」把不相干的政务站串成同站
PUBLIC_SUFFIXES = {
    "cn", "com", "net", "org", "gov.cn", "com.cn", "org.cn", "net.cn",
    "ac.cn", "edu.cn", "mil.cn", "gov.hk", "edu.hk",
}


def same_site(url: str, base_url: str) -> bool:
    """判断详情页 URL 是否属于源站（同主机或子域/父域）。

    列表页常混入「适老化无障碍服务」「友情链接」等图标外链，标题够长时会被
    当成新闻条目，抓详情页又必然失败。历史 728 篇入库文章的主机全部与源站
    一致，因此同站过滤是安全的。主机解析不出来时放行，避免误杀相对/异常 URL。
    """
    h = (urlparse(url).hostname or "").lower().removeprefix("www.")
    b = (urlparse(base_url).hostname or "").lower().removeprefix("www.")
    if not h or not b:
        return True
    if h == b or h.endswith("." + b):
        return True
    # b 是 h 的子域时才反向放行。但 gov.cn / com.cn 这类是公共后缀：
    # 若不拦住，"samr.gov.cn".endswith(".gov.cn") 会让市场监管总局首页把
    # 中国政府网的通稿当成本部新闻抓进来（所有政务站都同属 .gov.cn）。
    if h in PUBLIC_SUFFIXES:
        return False
    return b.endswith("." + h)


def _parse_date(text: str) -> datetime | None:
    for pat in DATE_PATTERNS:
        m = re.search(pat, text)
        if m:
            try:
                return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
    return None


def _parse_date_from_url(url: str) -> datetime | None:
    """从详情页 URL 里抽取精确发布日期（列表页无日期时的第一层兜底）。"""
    for pat in URL_DATE_PATTERNS:
        m = pat.search(url)
        if m:
            try:
                return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
    return None


def _detail_publish_date(soup: BeautifulSoup, raw_html: str) -> datetime | None:
    """详情页日期兜底：优先 meta 标签，其次带「发布时间」标签的短文本。

    不从正文里随便抓第一个日期——政策原文常引用历史年份，会错标发布时间。
    """
    for m in soup.find_all("meta"):
        key = m.get("name") or m.get("property") or m.get("itemprop") or ""
        if DETAIL_DATE_META_RE.search(str(key)):
            d = _parse_date(str(m.get("content") or ""))
            if d:
                return d
    # 微信公众号文章没有 meta 日期，发布时间写在内联脚本 var ct = "1763xxxxxx"。
    # 少数区县政府门户把本地新闻全文外链到官方公众号，需要这个兜底。
    m = re.search(r"""var\s+ct\s*=\s*["'](\d{10})["']""", raw_html)
    if m:
        try:
            return datetime.fromtimestamp(int(m.group(1)))
        except (ValueError, OSError):
            pass
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw_html))
    m = re.search(
        r"(?:发布时间|发布日期|发表时间|信息来源|来源)\s*[:：]?\s*"
        r"(20\d{2}[-/年.]\d{1,2}[-/月.]\d{1,2})", text[:20000]
    )
    return _parse_date(m.group(1)) if m else None


class Fetcher:
    """一个源站点对应一个 Fetcher 实例。"""

    def __init__(self, source):
        self.source = source
        self.selectors = source.selector_config or {}
        # 个别区县政府门户把新闻全文外链到官方微信公众号。默认同站过滤仍生效，
        # 只有显式登记的域名才放行，且逐源配置，不影响其他站点。
        self.allowed_hosts = {
            str(h).lower() for h in (self.selectors.get("allow_external_hosts") or [])
        }

    def _allow_external(self, url: str) -> bool:
        return (urlparse(url).hostname or "").lower() in self.allowed_hosts

    # 极少数站点尚未启用 https（实测 https 握手直接失败），保留明文访问。
    # 海关总署的 https 是自签证书链且回 504，只有 http 明文能返回完整页面。
    # 山东 / 广西 / 青海三个省级门户在本机 https 分别报 SSLV3 握手失败、
    # SNI unrecognized name、连接超时；curl 走 http 明文均稳定 200。
    HTTP_ONLY_HOSTS = {"www.maoming.gov.cn", "www.jieyang.gov.cn",
                       "gd.tobacco.gov.cn", "www.customs.gov.cn",
                       "www.shandong.gov.cn", "www.gxzf.gov.cn",
                       "www.qinghai.gov.cn",
                       # 山东/辽宁地级市门户：证书域名不匹配或 https 握手失败，
                       # 必须走 http 明文（2026-11-17 实测，均 http 200 / https 000）
                       "www.rizhao.gov.cn", "www.zaozhuang.gov.cn",
                       "www.dongying.gov.cn", "www.liaocheng.gov.cn",
                       "www.binzhou.gov.cn", "www.heze.gov.cn",
                       "www.anshan.gov.cn", "www.liaoyang.gov.cn",
                       # 山东区级门户第一批（淄博/威海/临沂部分）：https 证书域名不匹配，
                       # 实测 http 200 / https CERTIFICATE_VERIFY_FAILED（2026-11-18）
                       "www.zichuan.gov.cn", "www.zhangdian.gov.cn",
                       "www.boshan.gov.cn", "www.linzi.gov.cn",
                       "www.zhoucun.gov.cn", "www.huantai.gov.cn",
                       "www.gaoqing.gov.cn", "www.yiyuan.gov.cn",
                       "www.huancui.gov.cn", "www.wendeng.gov.cn",
                       "www.rongcheng.gov.cn", "www.rushan.gov.cn",
                       "www.junan.gov.cn", "www.mengyin.gov.cn",
                       # 山东区级门户第二批（青岛/济南/烟台/潍坊）：多数站 https 自签或
                       # TLS 握手失败、升级 https 回 502；裸 http 实测 200。
                       # 注意已实测 https 可用的 8 站（济阳/临朐/奎文/寒亭/寿光/招远/
                       # 海阳/龙口）不在此列，保持 https。
                       "www.qdsn.gov.cn", "www.qingdaoshibei.gov.cn",
                       "www.qdlc.gov.cn", "www.laoshan.gov.cn",
                       "www.huangdao.gov.cn", "www.chengyang.gov.cn",
                       "www.jimo.gov.cn", "www.jiaozhou.gov.cn",
                       "www.pingdu.gov.cn", "www.laixi.gov.cn",
                       "www.lixia.gov.cn", "www.shizhong.gov.cn",
                       "www.huaiyin.gov.cn", "www.tianqiao.gov.cn",
                       "www.licheng.gov.cn", "www.laiwu.gov.cn",
                       "www.gangcheng.gov.cn", "www.pingyin.gov.cn",
                       "www.shanghe.gov.cn",
                       "www.zhifu.gov.cn", "www.muping.gov.cn",
                       "www.changdao.gov.cn", "www.laiyang.gov.cn",
                       "www.laizhou.gov.cn", "www.penglai.gov.cn",
                       "www.weicheng.gov.cn", "www.fangzi.gov.cn",
                       "www.changle.gov.cn", "www.qingzhou.gov.cn",
                       "www.zhucheng.gov.cn", "www.anqiu.gov.cn",
                       "www.gaomi.gov.cn", "www.changyi.gov.cn",
                       # 广东区级门户（2026-11-18 实测）：以下站 https 自签/过期/
                       # 域名不匹配/TLS 协议不兼容，自动升级会失败；候选清单里
                       # 已用裸 http 实测 200，保持明文访问。
                       "www.lechang.gov.cn",
                       "www.gdjinping.gov.cn", "www.gdcy.gov.cn",
                       "www.chaonan.gov.cn", "www.chenghai.gov.cn", "www.nanao.gov.cn",
                       "www.jianghai.gov.cn", "www.kaiping.gov.cn", "www.enping.gov.cn",
                       "www.zjxs.gov.cn", "www.ptq.gov.cn", "www.zjmazhang.gov.cn",
                       "www.suixi.gov.cn", "www.xuwen.gov.cn",
                       "www.lianjiang.gov.cn", "www.leizhou.gov.cn",
                       "www.maonan.gov.cn", "www.dianbai.gov.cn", "www.gaozhou.gov.cn",
                       "www.huazhou.gov.cn", "www.xinyi.gov.cn", "www.meijiang.gov.cn",
                       "www.swchengqu.gov.cn", "www.gdhf.gov.cn", "www.luhe.gov.cn",
                       "www.gdyc.gov.cn", "www.zijin.gov.cn", "www.longchuan.gov.cn",
                       "www.lianping.gov.cn", "www.heping.gov.cn", "www.gddongyuan.gov.cn",
                       "www.yangdong.gov.cn", "www.yangxi.gov.cn",
                       "www.qingcheng.gov.cn", "www.fogang.gov.cn", "www.yangshan.gov.cn",
                       "www.gdls.gov.cn", "www.yingde.gov.cn", "www.lianzhou.gov.cn",
                       "www.jyrongcheng.gov.cn", "www.jiedong.gov.cn", "www.jiexi.gov.cn",
                       "www.huilai.gov.cn", "www.puning.gov.cn",
                       # 海南五指山市门户：https 握手失败，只有 http 明文可用（2026-11-19 实测）
                       "wzs.hainan.gov.cn",
                       # 四直辖市区县门户（2026-11-20 实测）：以下站 https 证书域名
                       # 不匹配/TLS 握手失败，curl 走 http 明文实测可解析列表+正文。
                       "www.jiading.gov.cn", "www.tjhb.gov.cn",
                       "www.fl.gov.cn", "www.cqlp.gov.cn", "www.cqsdj.gov.cn",
                       "www.cqwx.gov.cn", "www.cqxs.gov.cn", "www.psx.gov.cn",
                       "www.zhongxian.gov.cn",
                       # 福建市区县门户（2026-11-20 实测）：全部仅支持 http 明文，
                       # https 会 SSL 握手失败或证书主机名不匹配。
                       "www.changtai.gov.cn", "www.changting.gov.cn",
                       "www.chengxiang.gov.cn", "www.datian.gov.cn",
                       "www.dehua.gov.cn", "www.fjax.gov.cn",
                       "www.fjfa.gov.cn", "www.fjjn.gov.cn",
                       "www.fjjy.gov.cn", "www.fjlylc.gov.cn",
                       "www.fjmx.gov.cn", "www.fjnh.gov.cn",
                       "www.fjql.gov.cn", "www.fjsn.gov.cn",
                       "www.fjsx.gov.cn", "www.fjtn.gov.cn",
                       "www.fjxinluo.gov.cn", "www.fjyc.gov.cn",
                       "www.fjyx.gov.cn", "www.fuding.gov.cn",
                       "www.fuqing.gov.cn", "www.fzcangshan.gov.cn",
                       "www.fzcl.gov.cn", "www.fzja.gov.cn",
                       "www.fzlj.gov.cn", "www.fzmq.gov.cn",
                       "www.gl.gov.cn", "www.guangze.gov.cn",
                       "www.gutian.gov.cn", "www.haicang.gov.cn",
                       "www.huian.gov.cn", "www.huli.gov.cn",
                       "www.jiangle.gov.cn", "www.jiaocheng.gov.cn",
                       "www.jimei.gov.cn", "www.jinjiang.gov.cn",
                       "www.jo.gov.cn", "www.longhai.gov.cn",
                       "www.luoyuan.gov.cn", "www.mawei.gov.cn",
                       "www.minhou.gov.cn", "www.nanan.gov.cn",
                       "www.pc.gov.cn", "www.pingnan.gov.cn",
                       "www.pingtan.gov.cn", "www.pthj.gov.cn",
                       "www.ptlc.gov.cn", "www.ptxy.gov.cn",
                       "www.qg.gov.cn", "www.qzfz.gov.cn",
                       "www.qzlc.gov.cn", "www.qzlj.gov.cn",
                       "www.shanghang.gov.cn", "www.shaowu.gov.cn",
                       "www.shishi.gov.cn", "www.siming.gov.cn",
                       "www.smsy.gov.cn", "www.songxi.gov.cn",
                       "www.taijiang.gov.cn", "www.wp.gov.cn",
                       "www.wys.gov.cn", "www.xiangan.gov.cn",
                       "www.xianyou.gov.cn", "www.xiapu.gov.cn",
                       "www.xmta.gov.cn", "www.ya.gov.cn",
                       "www.yongding.gov.cn", "www.yongtai.gov.cn",
                       "www.ypzf.gov.cn", "www.zhenghe.gov.cn",
                       "www.zherong.gov.cn", "www.zhouning.gov.cn",
                       "www.zp.gov.cn", "yngm.gov.cn", "ynlx.gov.cn",
                       # 福建漳州 8 区县 + 东山县 + 顺昌县（2026-11-23 实测）：
                       # https 端口不可达（curl https 报 000），http 正常，
                       # 必须留在 http 明文，否则 _prefer_https 升级后连接超时。
                       "www.xc.gov.cn", "www.lwq.gov.cn",
                       "www.yunxiao.gov.cn", "www.zhangpu.gov.cn",
                       "www.zhaoan.gov.cn", "www.dongshandao.gov.cn",
                       "www.fjnj.gov.cn", "www.pinghe.gov.cn",
                       "www.huaan.gov.cn", "www.fjsc.gov.cn",
                       # 云南区县门户（2026-11-23 实测）：以下 20 域 https 不可达
                       # （443 无响应），http 明文正常，必须留在 http 以免
                       # _prefer_https 升级后连接超时/502。
                       "www.dayao.gov.cn", "www.hekou.gov.cn",
                       "www.kman.gov.cn", "www.kmcg.gov.cn",
                       "www.kmdc.gov.cn", "www.kmfm.gov.cn",
                       "www.kmgd.gov.cn", "www.kmjn.gov.cn",
                       "www.kmlq.gov.cn", "www.kmpl.gov.cn",
                       "www.kmsl.gov.cn", "www.kmsm.gov.cn",
                       "www.kmwh.gov.cn", "www.kmxd.gov.cn",
                       "www.kmxs.gov.cn", "www.kmyl.gov.cn",
                       "www.ljgucheng.gov.cn", "www.yuanjiang.gov.cn",
                       "ynyx.gov.cn", 
                       # 云南区县门户（2026-11-24 实测）：以下域名 https 端口
                       # 不可达或握手失败，http 明文正常，必须留在 http 以免
                       # _prefer_https 升级后连接超时/502。
                       "www.bc.gov.cn", "www.cnyl.gov.cn", "www.cxs.gov.cn",
                       "www.cxshb.gov.cn", "www.cxz.gov.cn", "www.daguan.gov.cn", "www.dayao.gov.cn",
                       "www.deqin.gov.cn", "www.dh.gov.cn", "www.dhlc.gov.cn", "www.dhlh.gov.cn",
                       "www.dhms.gov.cn", "www.dhyj.gov.cn", "www.diqing.gov.cn", "www.dlweishan.gov.cn",
                       "www.eryuan.gov.cn", "www.fugong.gov.cn", "www.gongshan.gov.cn", "www.hekou.gov.cn",
                       "www.heqing.gov.cn", "www.hh.gov.cn", "www.hhgj.gov.cn", "www.hhjs.gov.cn",
                       "www.hhky.gov.cn", "www.hhlc.gov.cn", "www.hhlx.gov.cn", "www.hhml.gov.cn",
                       "www.hhmz.gov.cn", "www.hhsp.gov.cn", "www.hhx.gov.cn", "www.hhyy.gov.cn",
                       "www.hongta.gov.cn", "www.huaning.gov.cn", "www.huize.gov.cn",
                       "www.jcx.gov.cn", "www.jianchuan.gov.cn", "www.jingdong.gov.cn", "www.jinggu.gov.cn",
                       "www.jinping.gov.cn", "www.kman.gov.cn", "www.kmcg.gov.cn", "www.kmdc.gov.cn",
                       "www.kmfm.gov.cn", "www.kmgd.gov.cn", "www.kmjn.gov.cn", "www.kmlq.gov.cn",
                       "www.kmpl.gov.cn", "www.kmsl.gov.cn", "www.kmsm.gov.cn", "www.kmwh.gov.cn",
                       "www.kmxd.gov.cn", "www.kmxs.gov.cn", "www.kmyl.gov.cn",
                       "www.lanping.gov.cn", "www.lijiang.gov.cn", "www.ljgucheng.gov.cn", "www.longling.gov.cn",
                       "www.longyang.gov.cn", "www.ludian.gov.cn", "www.lufeng.gov.cn", "www.luliang.gov.cn",
                       "www.luoping.gov.cn", "www.malong.gov.cn", "www.mdx.gov.cn", "www.menglian.gov.cn",
                       "www.midu.gov.cn", "www.ninger.gov.cn", "www.pezhenyuan.gov.cn",
                       "www.pingbian.gov.cn", "www.puershi.gov.cn", "www.qiaojia.gov.cn", "www.qj.gov.cn",
                       "www.qjfy.gov.cn", "www.ql.gov.cn", "www.rl.gov.cn", "www.sfs.gov.cn",
                       "www.shidian.gov.cn", "www.smqzf.gov.cn", "www.suijiang.gov.cn", "www.tengchong.gov.cn",
                       "www.tonghai.gov.cn", "www.weixi.gov.cn", "www.weixin.gov.cn", "www.xianggelila.gov.cn",
                       "www.xiangyun.gov.cn", "www.ximeng.gov.cn", "www.xinping.gov.cn", "www.xsbn.gov.cn",
                       "www.xw.gov.cn", "www.yangbi.gov.cn", "www.yaoan.gov.cn",
                       "www.ylx.gov.cn", "www.ym.gov.cn", "www.yncn.gov.cn",
                       "www.yncxym.gov.cn", "www.yndali.gov.cn", "www.ynjc.gov.cn",
                       "www.ynlf.gov.cn", "www.ynljys.gov.cn", "www.ynls.gov.cn",
                       "www.ynmh.gov.cn", "www.ynml.gov.cn", "www.ynnh.gov.cn",
                       "www.ynnl.gov.cn", "www.ynsz.gov.cn", "www.ynwd.gov.cn",
                       "www.ynws.gov.cn", "www.ypx.gov.cn", "www.yr.gov.cn",
                       "www.yuanjiang.gov.cn", "www.yuxi.gov.cn", "www.yxes.gov.cn",
                       "www.zgnj.gov.cn", "www.zhanyi.gov.cn", "www.ztyj.gov.cn", "www.zx.gov.cn",
                       "www.zyq.gov.cn", "ynys.gov.cn", "ynyx.gov.cn",
                       "ynzk.gov.cn"}

    @staticmethod
    def _prefer_https(url: str) -> str:
        """政府站点普遍已支持 https，统一升级；明文 http 易被网关/WAF 拦成 403。"""
        if not url.startswith("http://"):
            return url
        host = (urlparse(url).hostname or "").lower()
        if host in Fetcher.HTTP_ONLY_HOSTS:
            return url
        return "https://" + url[len("http://"):]

    # ---- HTTP ----
    def _client(self):
        return httpx.AsyncClient(
            headers={
                "User-Agent": config.USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
            timeout=config.FETCH_TIMEOUT,
            follow_redirects=True,
        )

    async def get(self, client: httpx.AsyncClient, url: str) -> str:
        url = self._prefer_https(url)
        waf.apply_cookie(client, url)
        try:
            await politeness.wait_turn(url)
            resp = await client.get(url)
            # 限流响应：立即退避该域名，不重试，让本条记为失败、下轮再抓
            if resp.status_code in (429, 503):
                politeness.note_rate_limited(url)
                raise RuntimeError(f"HTTP {resp.status_code} rate limited for {url}")
            # 创宇盾 521（ydclearance）：quickjs 解内联挑战后重放
            if waf.is_challenge(resp.status_code, resp.text):
                log.warning("WAF 521 challenge on %s, solving", url)
                if waf.solve(url, resp.text):
                    waf.apply_cookie(client, url)
                    resp = await client.get(url)
            # 创宇盾新版 412（WZWS）：混淆 VM 需完整 DOM，交给本机 Chrome headless
            elif waf.is_wzws_challenge(resp.status_code, resp.text):
                log.warning("WAF 412 challenge on %s, warming via Chrome", url)
                waf.invalidate(url)
                if await waf.solve_wzws(url, force=True):
                    # 412 通行 token 常与单个 URL 绑定，cookie 重放未必放行；
                    # 优先用浏览器渲染好的同一 URL 页面，一步到位。
                    rendered = waf.take_chrome_html(url)
                    if rendered:
                        return rendered
                    waf.apply_cookie(client, url)
                    resp = await client.get(url)
            # 人社部：200 但整页只有设置 EO_Bot_Ssid 的挑战 JS
            elif waf.is_eo_challenge(resp.status_code, resp.text):
                log.warning("EO bot challenge on %s, solving", url)
                if waf.solve_eo(url, resp.text):
                    waf.apply_cookie(client, url)
                    resp = await client.get(url)
            # window.open 一次性参数挑战（福建南平系等）：200 + 小体积混淆 JS，
            # 解出带 token 的放行 URL 后重放；放行窗口短暂，需立即重放。
            elif waf.is_lmcl_challenge(resp.status_code, resp.text):
                log.warning("window.open challenge on %s, solving", url)
                target = waf.solve_lmcl(url, resp.text)
                if target:
                    # 这类站点多为 http-only，且 https 证书可能已过期；
                    # 放行 URL 统一按 http 请求，避免证书校验失败。
                    if target.startswith("https://"):
                        target = "http://" + target[len("https://"):]
                    resp = await client.get(target)
                    if waf.is_lmcl_challenge(resp.status_code, resp.text):
                        # 放行 URL 仍返回挑战：改用 curl 直连放行 URL
                        return await self._curl_get(target)
            resp.raise_for_status()
            politeness.note_success(url)
            return self._decode(resp)
        except (
            httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError,
            httpx.HTTPStatusError,
            # ProxyError 与 ConnectError 同为 TransportError 的平行子类，原捕获
            # 列表漏掉它：站点走代理返回 502 时会直接抛出、无法走 curl 兜底
            # （2026-11-23 实测福建漳州 8 区县 + 东山县即因此抓不到）。
            httpx.ProxyError,
        ) as e:
            # 国密 TLS 不兼容、网关 403/429、WAF 挑战等：交给 curl 子进程直连兜底。
            # curl 走独立进程链路，能绕过 Python 侧的连接/代理限制。
            log.warning("httpx failed for %s (%s), fallback to curl", url, str(e)[:80])
            return await self._curl_get(url)

    @staticmethod
    def _detect_encoding(content: bytes, header_encoding: str | None) -> str:
        """探测网页真实编码。

        政务站常见「HTTP 头不带 charset、只在 HTML 里写 <meta charset=gb2312>」
        的情况，此时 httpx 会默认按 utf-8 解码，中文全部变成乱码
        （元江县等源曾整站乱码）。优先级：
          1. HTTP 头明确声明且不是 utf-8 → 用它；
          2. HTML 的 meta charset 声明 → 用它；
          3. 内容像 UTF-8 → utf-8；
          4. 兜底 gb18030（GB2312/GBK 的超集，能解出生僻字）。
        """
        head = content[:4096]
        # 1) HTTP 头声明
        enc = (header_encoding or "").strip().lower()
        if enc and enc not in ("utf-8", "utf8", "us-ascii", "ascii"):
            if enc in ("gb2312", "gbk", "gb-2312", "gb_2312"):
                return "gb18030"
            return enc
        # 2) meta 声明
        m = re.search(rb'charset\s*=\s*["\']?\s*([A-Za-z0-9_\-]+)', head, re.I)
        if m:
            meta = m.group(1).decode("ascii", "ignore").lower()
            if meta in ("gb2312", "gbk", "gb-2312", "gb_2312"):
                return "gb18030"
            if meta not in ("utf-8", "utf8"):
                return meta
        # 3) 内容像不像 UTF-8
        try:
            content.decode("utf-8")
            return "utf-8"
        except UnicodeDecodeError:
            pass
        # 4) 兜底
        return "gb18030"

    @staticmethod
    def _decode(resp: httpx.Response) -> str:
        enc = Fetcher._detect_encoding(resp.content, resp.encoding)
        try:
            return resp.content.decode(enc)
        except (UnicodeDecodeError, LookupError):
            return resp.content.decode("gb18030", errors="replace")

    async def _curl_get(self, url: str, attempts: int = 4) -> str:
        """curl 子进程直连兜底。

        代理链路（HTTP_PROXY/NO_PROXY 环境变量）对部分政务站点会返回
        「CONNECT tunnel failed, response 502」，而同一 URL 直连完全正常
        （2026-11-23 实测福建漳州 8 区县 + 东山县）。因此：
          * 首次尝试走默认（尊重环境代理）；
          * 失败后重试并显式 --noproxy '*' 绕过代理直连；
          * 仍失败则按原样抛错。
        """
        last_err: Exception | None = None
        for attempt in range(attempts):
            # -w 把状态码写在末尾分隔符后，避免把 403/WAF 挑战页当成正文入库
            marker = "\n__CURL_HTTP_CODE__:"
            cmd = [
                # -k：部分政务站（WAF 如 sansec、CDN）证书链在系统 CA 中不完整，
                # 严格校验会直接失败；这些是公开政务信息，跳过证书校验可接受。
                "curl", "-sS", "-L", "-k", "--compressed", "-m", str(config.FETCH_TIMEOUT),
                "-A", config.USER_AGENT, "-H", "Accept-Language: zh-CN,zh;q=0.9",
            ]
            if attempt > 0:
                # 第二次起绕过代理直连；偶发失败多为代理/连接池短暂抖动，
                # 退避后重试即可（实测同一 URL 重试即恢复 200）。
                cmd += ["--noproxy", "*"]
            cmd += ["-w", marker + "%{http_code}", url]
            ck = waf.cookie_header(url)
            if ck:
                cmd[1:1] = ["-b", ck]
            await politeness.wait_turn(url)
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                last_err = RuntimeError(
                    f"curl failed: {stderr.decode(errors='ignore')[:200]}")
                if attempt < attempts - 1:
                    await asyncio.sleep(2.0 * (attempt + 1))
                    continue
                raise last_err
            # curl 拿不到 HTTP 头里的 charset，只能从内容自身探测：
            # 直接先试 utf-8 会把 GBK 字节序列宽松解码成乱码且不报错，
            # 所以按 meta 声明 / UTF-8 合法性 / gb18030 兜底的顺序来。
            enc = Fetcher._detect_encoding(stdout, None)
            try:
                text = stdout.decode(enc)
            except (UnicodeDecodeError, LookupError):
                text = stdout.decode("gb18030", errors="replace")
            if marker in text:
                body, _, code = text.rpartition(marker)
                code = code.strip()[:3]
                if code in ("429", "503"):
                    politeness.note_rate_limited(url)
                    raise RuntimeError(f"HTTP {code} rate limited for {url}")
                if not code.startswith("2"):
                    last_err = RuntimeError(f"HTTP {code} for {url}")
                    if attempt < attempts - 1:
                        await asyncio.sleep(2.0 * (attempt + 1))
                        continue
                    raise last_err
            politeness.note_success(url)
            text = body
        return text

    async def _curl_post(self, url: str, data: dict, json_body: bool = False) -> str:
        """用 curl 提交 POST（JSON 列表接口）。

        江西 jpaas 数融接口在 Python httpx 下报 SSL unsafe legacy renegotiation，
        curl 走系统 OpenSSL 可正常握手，故与 _curl_get 一样用子进程兜底。
        data 的键可写成 ``websiteCode[]`` 这类数组参数，curl --data-urlencode
        会原样编码，服务端按 jQuery $.ajax 约定解析。
        json_body=True 时改为发送 JSON 请求体（Content-Type: application/json），
        用于只认 JSON body 的接口（如青岛即墨 TRS 的 /display/document/page，
        用表单格式提交会返回 "data": null）。
        """
        marker = "\n__CURL_HTTP_CODE__:"
        cmd = [
            "curl", "-sS", "-L", "--compressed", "-m", str(config.FETCH_TIMEOUT),
            "-A", config.USER_AGENT, "-H", "Accept-Language: zh-CN,zh;q=0.9",
            "-H", "X-Requested-With: XMLHttpRequest",
        ]
        if json_body:
            import json as _json
            cmd += ["-H", "Content-Type: application/json;charset=utf-8",
                    "--data-binary", _json.dumps(data or {}, ensure_ascii=False)]
        else:
            for key, value in (data or {}).items():
                cmd += ["--data-urlencode", f"{key}={value}"]
        cmd += ["-w", marker + "%{http_code}", url]
        await politeness.wait_turn(url)
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"curl POST failed: {stderr.decode(errors='ignore')[:200]}")
        text = stdout.decode("utf-8", errors="ignore")
        if marker in text:
            body, _, code = text.rpartition(marker)
            code = code.strip()[:3]
            if code in ("429", "503"):
                politeness.note_rate_limited(url)
                raise RuntimeError(f"HTTP {code} rate limited for {url}")
            if not code.startswith("2"):
                raise RuntimeError(f"HTTP {code} for {url}")
            politeness.note_success(url)
            text = body
        return text

    # ---- 列表页 ----
    async def fetch_list(self, max_items: int = 50, page: int = 1) -> list[ListItem]:
        """取列表页。page=1 用原始 URL；page>1 按 page_pattern 或常见规则推导。

        推导不出分页 URL 时返回空列表，runner 据此停止翻页，绝不猜着打 404。
        翻页（page>1）遇到 404/410 视为「没有下一页」返回空列表——多数政务站
        只有单页栏目，推index_2.html 本就会 404；若冒泡成异常会把整源记为
        失败、连续 3 轮误触发熔断。首页 404 仍照常抛错（那才是真的源故障）。
        """
        try:
            return await self._fetch_list_page(max_items, page)
        except RuntimeError as e:
            msg = str(e)
            if page > 1 and ("HTTP 404" in msg or "HTTP 410" in msg):
                return []
            raise

    async def _fetch_list_page(self, max_items: int, page: int) -> list[ListItem]:
        def _url(base: str) -> str | None:
            if page <= 1:
                return base
            return page_url(base, page, self.selectors)

        if self.source.fetch_type == "json":
            api = _url(self.selectors.get("list_api") or self.source.list_url)
            if not api:
                return []
            async with self._client() as client:
                raw = await self.get(client, api)
            return self._parse_json_list(raw)[:max_items]
        if self.source.fetch_type == "json_post":
            api = _url(self.selectors.get("list_api") or self.source.list_url)
            if not api:
                return []
            raw = await self._curl_post(
                api, self.selectors.get("post_data") or {},
                json_body=bool(self.selectors.get("post_json")),
            )
            return self._parse_json_list(raw)[:max_items]
        if self.source.fetch_type == "html_api":
            api = _url(self.selectors.get("list_api") or self.source.list_url)
            if not api:
                return []
            async with self._client() as client:
                raw = await self.get(client, api)
            fragment = self._extract_api_html(raw)
            if not fragment:
                return []
            list_base = (self.selectors.get("list_base")
                         or self.source.base_url or self.source.list_url)
            return self._parse_list(fragment, list_base=list_base)[:max_items]
        url = _url(self.source.list_url)
        if not url:
            return []
        async with self._client() as client:
            html = await self.get(client, url)
        if self.source.fetch_type == "rss":
            return self._parse_rss(html)[:max_items]
        items = self._parse_list(html, list_base=url)
        if len(items) < 5:
            # 云南大理/楚雄等站：列表 DOM 里锚文本为空（标题由前端 JS 填），
            # 数据放在页面内嵌的 var articleList = [...] 里。
            extra = self._parse_embedded_json_list(html)
            if extra:
                known = {i.url for i in items}
                items = items + [i for i in extra if i.url not in known]
        return items[:max_items]

    def _parse_embedded_json_list(self, html_text: str) -> list[ListItem]:
        """从 HTML 内嵌的 JS 数据块里提取文章列表。

        云南大理/楚雄等站（``/xxxrmzf/c<id>/pc/list.html``）把栏目数据放在
        页面内的 ``var articleList = [{...}]`` 里：每条含 title/showTitle、
        pubDate、urls.pc（详情页地址）。这些链接的 DOM 锚文本为空（标题由
        前端 JS 填充），常规 DOM 解析一条都拿不到，但数据块里字段完整。

        返回 ListItem 列表；解析不到返回空列表。
        """
        import json

        # 常见变量名：articleList / articleData / recordList / listData 等
        var_pat = re.compile(
            r"var\s+(?:articleList|articleData|recordList|listData|dataList|contentList)"
            r"\s*=\s*(\[)", re.S)
        out: list[ListItem] = []
        seen: set[str] = set()
        base = self.source.base_url or self.source.list_url
        for m in var_pat.finditer(html_text):
            start = m.start(1)
            # 用括号配平截取完整 JSON 数组（跳过字符串里的括号）
            depth, i, in_str, esc = 0, start, False, False
            while i < len(html_text):
                ch = html_text[i]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                else:
                    if ch == '"':
                        in_str = True
                    elif ch == "[":
                        depth += 1
                    elif ch == "]":
                        depth -= 1
                        if depth == 0:
                            break
                i += 1
            if depth != 0:
                continue
            blob = html_text[start:i + 1]
            try:
                rows = json.loads(blob)
            except Exception:
                # 个别条目尾逗号 / 单引号，宽松处理
                try:
                    rows = json.loads(re.sub(r",\s*([\]}])", r"\1", blob))
                except Exception:
                    continue
            if not isinstance(rows, list):
                continue
            for a in rows:
                if not isinstance(a, dict):
                    continue
                title = (a.get("title") or a.get("showTitle") or a.get("name")
                         or a.get("docTitle") or "")
                title = _clean_title(str(title))
                if not title or len(title) < 6:
                    continue
                url = ""
                urls = a.get("urls")
                if isinstance(urls, str):
                    # 这套 CMS 把 urls 存成 JSON 字符串：'{"pc":"/xxx/content_1.html"}'
                    try:
                        urls = json.loads(urls)
                    except Exception:
                        urls = None
                if isinstance(urls, dict):
                    for key in ("pc", "html", "web", "mobile"):
                        v = urls.get(key)
                        if isinstance(v, str) and v:
                            url = v
                            break
                if not url:
                    for key in ("url", "link", "href", "docUrl"):
                        v = a.get(key)
                        if isinstance(v, str) and v:
                            url = v
                            break
                if not url:
                    continue
                url = urljoin(base, url.strip())
                if url in seen:
                    continue
                seen.add(url)
                pub = None
                for key in ("pubDate", "publishTime", "pubDateStr", "releaseTime",
                            "createTime", "date", "DOCRELPUBTIME"):
                    v = a.get(key)
                    if isinstance(v, str) and v.strip():
                        pub = _parse_date(v.strip())
                        if pub:
                            break
                out.append(ListItem(url=url, title=title, publish_time=pub))
                if len(out) >= 100:
                    return out
        return out

    def _parse_json_list(self, raw: str) -> list[ListItem]:
        """解析 JSON 接口列表。

        兼容四种格式：
        - 珠海 postmeta：{"articles": [{"title","url","publish_time": 时间戳}]}
        - 中国政府网静态列表：顶层数组 [{"TITLE","URL","DOCRELPUBTIME": "2026-11-07"}]
        - 金融监管总局：{"data":{"rows":[{"docTitle","publishDate","docId"}]}}
          这类接口不返回 URL，用 selector_config.url_template 按字段拼详情页地址。
        """
        import json

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            log.warning("json list parse failed for %s", self.source.name)
            return []
        payload = (data.get("data") if isinstance(data, dict) else None) or {}
        if not isinstance(payload, dict):
            payload = {}
        if isinstance(data, list):
            rows = data
        elif isinstance(data, dict):
            # 只接受 list 值：江西 data.rows 是条数(int=30)，不是数组，
            # 直接 or 会取到整数导致 for 迭代报错；真正的数组在 data.results。
            def _first_list(src, keys):
                for k in keys:
                    v = src.get(k)
                    if isinstance(v, list):
                        return v
                return []

            rows = (_first_list(data, ("articles", "list"))
                    or _first_list(payload, ("articles", "rows", "results")))
        else:
            rows = []
        items = []
        base = self.source.base_url or self.source.list_url
        list_base = self.selectors.get("list_base") or base
        url_template = self.selectors.get("url_template") or ""
        for a in rows:
            if not isinstance(a, dict):
                continue
            # 江西 jpaas 数融：每条是 {"index":..,"source":{title,pubDate,urls,redirectUrl}}
            if "source" in a and isinstance(a["source"], dict):
                a = a["source"]
            title = _clean_title(str(a.get("title") or a.get("TITLE")
                                     or a.get("docTitle") or a.get("docSubtitle") or ""))
            if url_template:
                url = re.sub(r"\{(\w+)\}",
                             lambda m: str(a.get(m.group(1)) or ""), url_template)
            else:
                url = str(a.get("url") or a.get("URL") or a.get("link")
                          or a.get("linked_url") or a.get("docPubUrl")
                          or "").strip()
            if not url:
                # 江西：urls 是 JSON 字符串或 dict，取 pc 栏目地址；缺 pc 时退回 redirectUrl
                urls = a.get("urls")
                if isinstance(urls, str):
                    try:
                        urls = json.loads(urls)
                    except (ValueError, TypeError):
                        urls = {}
                if isinstance(urls, dict):
                    url = str(urls.get("pc") or "").strip()
                if not url:
                    url = str(a.get("redirectUrl") or "").strip()
            if url and not url.startswith(("http://", "https://")):
                url = urljoin(list_base, url)  # 相对路径按栏目页拼接，不能用 API 地址
            url = self._prefer_https(url)
            if not title or not url or len(title) < 8:
                continue
            # 政府网 JSON 里混有新华网/央视外链，只保留源站文章
            if not same_site(url, base) and not self._allow_external(url):
                continue
            pub = None
            ts = (a.get("publish_time") or a.get("DOCRELPUBTIME")
                  or a.get("pubDate") or a.get("first_publish_time")
                  or a.get("publishDate"))
            if isinstance(ts, (int, float)) and ts > 10**12:
                pub = datetime.fromtimestamp(ts / 1000)
            elif isinstance(ts, (int, float)) and ts > 10**9:
                pub = datetime.fromtimestamp(ts)
            elif ts:
                pub = _parse_date(str(ts))
            items.append(ListItem(url=url, title=title, publish_time=pub))
        return items

    @staticmethod
    def _extract_api_html(raw: str) -> str:
        """从 JSON 接口响应里取出内嵌的列表 HTML 片段（济南 jpaas 等）。

        默认取 data.html；可用 selector_config.json_path 指定点分路径，
        例如 "data.html"、"result.content"。取不到时返回空串。
        """
        import json

        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return ""
        node = data
        for key in ("data", "html"):
            if isinstance(node, dict):
                node = node.get(key)
            else:
                return ""
        return node if isinstance(node, str) else ""

    def _parse_rss(self, xml: str) -> list[ListItem]:
        import feedparser

        feed = feedparser.parse(xml)
        items = []
        for e in feed.entries:
            published = None
            if getattr(e, "published_parsed", None):
                import time

                published = datetime.fromtimestamp(time.mktime(e.published_parsed))
            items.append(ListItem(url=e.link, title=e.title, publish_time=published))
        return items

    def _parse_list(self, html: str, list_base: str = "") -> list[ListItem]:
        # html_api 场景片段里的相对链接要按真实栏目页拼接，不能用 API URL。
        link_base = list_base or self.source.list_url
        soup = BeautifulSoup(html, "lxml")
        sel = self.selectors.get("item") or "a"
        nodes = list(soup.select(sel))
        # TRS WCM / jpage 站点（山东日照、泰安、威海等）把首屏列表放在
        # <script> 里的 <recordset><![CDATA[<li><a href=...>标题</a></li>]]>
        # 中，lxml 不会把 CDATA 里的 <a> 解析成元素，普通 select 拿到 0 条。
        # 常规 DOM 里若没有可识别的文章链接（导航/栏目 <a> 不算），补解析 CDATA
        # 片段，交给下面同一套过滤逻辑。判定用「文章链接数」而非 <a> 总数：
        # 这些站导航 <a> 常有几十个，但正文列表全在 CDATA 里。
        def _article_href_count(ns) -> int:
            n = 0
            for a in ns:
                href = (a.get("href") or "").strip()
                if not re.search(r"(post_|content/|content_\d+|art/|\.(html|shtml|htm)$)", href):
                    continue
                # 栏目首页 index.html 不是文章，不计入（导航链接都是这类）
                if re.search(r"/index(_\d+)?\.(html?|shtml|htm)$", href, re.I):
                    continue
                n += 1
            return n

        if _article_href_count(nodes) < 5:
            # 情形一：TRS WCM / jpage 站点把首屏列表放在 <script> 里的
            # <recordset><![CDATA[<li><a href=...>标题</a></li>]]> 中，lxml 不会把
            # CDATA 里的 <a> 解析成元素。
            if "<![CDATA[" in html:
                for block in re.findall(r"<!\[CDATA\[(.*?)\]\]>", html, re.S):
                    if "<a" not in block:
                        continue
                    nodes.extend(BeautifulSoup(block, "lxml").select(sel))
            # 情形二：document.write('<a href="...">标题</a>') 动态输出列表
            # （北京市房山区等），<a> 藏在 JS 字符串里，两种解析器都不认。
            # 这里把脚本里 document.write 的 HTML 片段抠出来单独解析。
            # 实现要点：JS 字符串里的引号常被转义（\'），用正则按引号配对会在
            # 转义处提前截断，所以改为「按 document.write( 切分 → 再取首段引号内容」。
            if _article_href_count(nodes) < 5:
                for seg in html.split("document.write(")[1:]:
                    m = re.match(r"\s*'((?:[^'\\]|\\.)*)'", seg[:600], re.S) \
                        or re.match(r'\s*"((?:[^"\\]|\\.)*)"', seg[:600], re.S)
                    if not m:
                        continue
                    frag = (m.group(1).replace('\\"', '"').replace("\\'", "'")
                                .replace("\\/", "/"))
                    if "<a" not in frag:
                        continue
                    nodes.extend(BeautifulSoup(frag, "lxml").select(sel))
        seen, items = set(), []
        for a in nodes:
            # 部分站点（如增城）链接写成 href=" http://..."，前导空格会让
            # urljoin 产出带空格的 URL，后续 httpx 报 UnsupportedProtocol。
            href = (a.get("href") or "").strip()
            title = _clean_title(a.get("title") or _title_from_link(a))
            if not href or not title or len(title) < 8:
                continue
            url = self._prefer_https(urljoin(link_base, href))
            if not same_site(url, self.source.base_url or self.source.list_url) \
                    and not self._allow_external(url):
                continue
            # 中央部委站大量使用 .htm 后缀（财政部 / 农业农村部 / 中国政府网），
            # 旧规则只认 .html|.shtml，会把整页新闻全部滤掉。
            if not self._allow_external(url) and not re.search(
                    r"(post_|content/|content_\d+|art/|\.(html|shtml|htm)$)", url):
                continue
            # 栏目首页（/index.html、/index_2.html 等）不是新闻详情，
            # 抓进来只会得到机构名标题 + 空正文，直接排除。
            # 但人民银行把每篇文章放在独立数字目录里，详情页恰是 /<14位时间戳>/index.html，
            # 这类带长数字 ID 的路径是文章，必须放行。
            is_index = re.search(r"/index(_\d+)?\.(html?|shtml|htm)$", url, re.I)
            has_article_id = re.search(r"/\d{8,}/", url) or re.search(
                r"(t20\d{6}_\d+|art_[0-9a-f]{16,}|content_\d+)", url, re.I
            )
            if not self._allow_external(url) and is_index and not has_article_id \
                    and not re.search(r"(post_|content/|art/)", url):
                continue
            if url in seen:
                continue
            seen.add(url)
            # 日期：从链接的直接父容器逐层向上找（最多 3 层）。
            # 白云区把标题放 div.tit、日期放 div.box，只看父层会漏掉日期；
            # 逐层由内向外、并截断到 600 字符，避免误取到相邻条目的日期。
            pub, node = None, a.parent
            for _ in range(3):
                if node is None:
                    break
                block = str(node)
                # 整块里出现多条新闻链接 = 已经到了列表容器，再往上找只会
                # 把首条日期错配给所有条目，直接停。
                if block.count("content/post_") > 1:
                    break
                ctx = re.sub(r"<[^>]+>", " ", block)[:600]
                pub = _parse_date(ctx)
                if pub:
                    break
                node = node.parent
            if pub is None:
                pub = _parse_date(str(a)) or _parse_date_from_url(url)
            items.append(ListItem(url=url, title=title, publish_time=pub))
        return items

    # ---- 详情页 ----
    @staticmethod
    def _rewrite_content_dir(url: str, base_dir: str, root: str) -> str | None:
        """政务公开目录站 JS 壳页 → /gkmlpt/content/{a}/{b}/post_{id}.html。"""
        m = re.search(r"/content/post_(\d+)\.html$", url)
        if not m or not base_dir:
            return None
        pid = int(m.group(1))
        return f"{root.rstrip('/')}/{base_dir.strip('/')}/{pid // 1000000}/{pid // 1000}/post_{pid}.html"

    async def fetch_detail(self, url: str) -> Detail:
        # 政务公开目录型站点（南澳等）的文章链接是 JS 跳转壳：真实地址在
        # /gkmlpt/content/{id//1e6}/{id//1000}/post_{id}.html。配置 content_dir_base
        # 时按 post_id 重写到真实地址，避免抓到 253 字节的空壳页。
        base_dir = self.selectors.get("content_dir_base")
        if base_dir:
            rewritten = self._rewrite_content_dir(
                url, base_dir, self.source.base_url or "")
            if rewritten:
                url = rewritten
        # 金融监管总局的 ItemDetail.html 是 JS 空壳，正文在 SelectByDocId 接口里。
        # 配置 detail_api_template 时把详情页 URL 里的 docId 映射到接口。
        tmpl = self.selectors.get("detail_api_template") or ""
        m = re.search(r"docId=(\d+)", url) if tmpl else None
        async with self._client() as client:
            await asyncio.sleep(config.FETCH_DELAY_SECONDS)
            if m:
                raw = await self.get(client, tmpl.format(docId=m.group(1)))
                return self._extract_api_detail(raw)
            html = await self.get(client, url)
        return self._extract_detail(html)

    @staticmethod
    def _extract_api_detail(raw: str) -> Detail:
        """解析 JSON 详情接口的 docClob（Word 粘贴的 HTML 片段）。"""
        import json

        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return Detail()
        payload = data.get("data") if isinstance(data, dict) else None
        if not isinstance(payload, dict):
            return Detail()
        pub = _parse_date(str(payload.get("publishDate") or ""))
        body = payload.get("docClob") or payload.get("content") or ""
        if not body:
            return Detail(publish_time=pub)
        soup = BeautifulSoup(body, "lxml")
        for t in soup(["script", "style", "nav", "header", "footer", "iframe", "form"]):
            t.decompose()
        # Word 粘贴的 HTML 会把一句话拆进多个 <span>（「为 进一步完善 保险 公司」），
        # 按空格合并而非逐行切分，再清掉汉字之间被插入的空格。
        text = re.sub(r"\s+", " ", soup.get_text(" ")).strip()
        text = re.sub(r"(?<=[\u4e00-\u9fff，。、；：（）])\s+"
                      r"(?=[\u4e00-\u9fff，。、；：（）])", "", text)
        text = re.sub(r"\s{2,}", " ", text).strip()
        text = "\n".join(_clean_text_lines([text])) if text else ""
        return Detail(content_text=text, content_html=body, publish_time=pub)

    def _extract_detail(self, html: str) -> Detail:
        soup = BeautifulSoup(html, "lxml")
        pub = _detail_publish_date(soup, html)
        # 有显式 content 选择器时保留 <form>：临沂等站把正文放在 form 容器内，
        # 一律 decompose form 会把正文一起删掉。无自定义选择器时仍按原样清理。
        custom_content = self.selectors.get("content")
        strip_tags = ["script", "style", "nav", "header", "footer", "iframe"]
        if not custom_content:
            strip_tags.append("form")

        # 正文容器候选（政务站常见形态）：
        #   #zoom/#zoombox/#ivs_content/.TRS_Editor（通用）
        #   #zoomcon/.zw（南方网建站平台，广东多数地市）
        #   [id^=vsb_content]/.wzcon/.v_news_content（江苏、云南楚雄系等，
        #     详情页形如 /info/<栏目id>/<id>.htm，正文在 form 容器内）
        content_selectors = (
            custom_content,
            "#zoom", "#zoombox", "#ivs_content", ".TRS_Editor",
            "#zoomcon", ".zw",
            "[id^=vsb_content]", ".wzcon", ".v_news_content",
            "#vsb_content", ".news_content", ".news_txt",
            ".content_article", ".article-content", ".article", ".main-txt",
            ".conNews", ".detailCon", ".tyxl_nr_con", ".UCAP-CONTENT",
            "#content", ".content", "article",
        )

        # 先在「未清理」的 soup 上定位正文容器：部分站（如云南楚雄系）把整个正文
        # 放在 <form> 里（如 div#vsb_content_4 的直接父级就是 form），
        # 先 decompose form 会把正文一并删掉，导致正文提取为空。
        pre_node = None
        for sel in content_selectors:
            if not sel:
                continue
            n = soup.select_one(sel)
            if n and len(n.get_text(strip=True)) > (20 if sel == custom_content else 80):
                pre_node = n
                break

        # 正文容器在 form 内时，保留 form 不清理（否则正文被连带删除）
        keep_form = False
        if pre_node is not None:
            for anc in pre_node.parents:
                if getattr(anc, "name", None) == "form":
                    keep_form = True
                    break
        tags = [t for t in strip_tags if not (t == "form" and keep_form)]
        for t in soup(tags):
            t.decompose()

        node = None
        if pre_node is not None and pre_node.parent is not None:
            # 容器本体未被 decompose 掉，直接采用
            node = pre_node
        for sel in content_selectors:
            if not sel:
                continue
            node = soup.select_one(sel)
            # 显式配置的正文容器可信，任免公告之类 <80 字的短稿也要收；
            # 内置兜底选择器仍要求 80 字，避免误把导航块当正文。
            min_len = 20 if sel == custom_content else 80
            if node and len(node.get_text(strip=True)) > min_len:
                break
            node = None
        if node is None:
            node = self._heuristic_main_block(soup)
        if node is None:
            return Detail(publish_time=pub)
        raw = _text_from_node(node)
        if _is_footer_only(raw):
            return Detail(publish_time=pub)
        text = "\n".join(_clean_text_lines(raw.splitlines()))
        return Detail(content_text=text, content_html=str(node), publish_time=pub)

    @staticmethod
    def _heuristic_main_block(soup: BeautifulSoup):
        """启发式：取 <p> 文本量最大的容器。"""
        best, best_len = None, 0
        for cand in soup.find_all(["div", "section", "td"]):
            p_len = sum(len(p.get_text(strip=True)) for p in cand.find_all("p"))
            if p_len > best_len:
                best, best_len = cand, p_len
        return best if best_len > 80 else None
